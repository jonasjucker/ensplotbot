import datetime
import os
import threading
import time

from constants import ALL_EPSGRAM, TIME_FORMAT
from location import APILocation, PlotSet
from logger_config import logger
from opencharts import (RateLimited, RateLimiter, download_png, floor_to_run_hour,
                        get_json, is_png, newest_run, previous_run)


class EcmwfApi():
    """Prefetches the meteograms of all stations.

    `refresh()` is blocking and meant to run in a background thread. For the
    newest run it downloads every meteogram that is not on disk yet:
    stations in `priority` first, then the others. Each plot is stored as
    `<data_dir>/<YYYYMMDDHH>/<station>_<epsgram>.png` as soon as it arrives,
    so a failed attempt only fetches the missing plots next time, also after
    a restart. A station keeps serving its previous complete run until all
    plots of the new run are there.

    Asking for a plot's link is also the check whether the run is available.
    A station that fails waits `retry_delay` seconds. A run that has not
    worked for any station yet and fails for `failures_until_wait`
    stations is most likely not published: it is not asked for again
    during `retry_delay` seconds. So a single broken station doesn't block
    the others, and an unpublished run costs only a few requests.
    """

    PRODUCT = 'opencharts_meteogram'

    def __init__(self,
                 station_config,
                 data_dir='plots',
                 limiter=None,
                 run_hours=(0, 12),
                 retry_delay=120,
                 failures_until_wait=3):
        self._stations = {
            s['name']: APILocation(**s)
            for s in station_config
        }
        self._data_dir = data_dir
        self._limiter = limiter if limiter is not None else RateLimiter()
        self._run_hours = run_hours
        self._retry_delay = retry_delay
        self._failures_until_wait = failures_until_wait

        self._refresh_lock = threading.Lock()
        self._state_lock = threading.Lock()
        # runs that worked for at least one station
        self._confirmed_runs = set()
        # run -> time.monotonic() before which it is not tried again
        self._run_retry_after = {}
        # run -> stations that failed while the run was not confirmed
        self._run_failures = {}

    # ---- state shared with the bot (thread safe) ----

    def latest_plots(self, station_name):
        with self._state_lock:
            return self._stations[station_name].ready

    def pending_broadcast(self, station_name):
        with self._state_lock:
            station = self._stations[station_name]
            if (station.ready and station.ready.base_time
                    != station.broadcasted_base_time):
                return station.ready
            return None

    def mark_broadcasted(self, station_name, base_time):
        with self._state_lock:
            self._stations[station_name].broadcasted_base_time = base_time

    def missing_stations(self, station_names):
        """Stations of `station_names` that have no plots yet."""
        with self._state_lock:
            return [
                n for n in station_names if self._stations[n].ready is None
            ]

    # ---- refresh (runs in a background thread) ----

    def refresh(self, priority=(), should_stop=None):
        """Download missing plots, stations in `priority` first.

        `should_stop` is checked between stations: when it returns True the
        pass ends early, e.g. to start again with a new priority.
        """
        if not self._refresh_lock.acquire(blocking=False):
            logger.debug('Meteogram refresh already running')
            return
        try:
            if self._limiter.paused:
                logger.debug('Meteogram refresh paused after rate limit')
                return
            newest = self._newest_run()
            for station in self._ordered(priority):
                if should_stop and should_stop():
                    logger.debug('Meteogram refresh interrupted')
                    return
                self._update_station(station, newest)
        except RateLimited as e:
            self._limiter.pause()
            logger.warning(
                f'{e}, pausing requests for {self._limiter.cooldown}s')
        except Exception as e:
            logger.warning(f'Meteogram refresh failed: {e}')
        finally:
            self._refresh_lock.release()

    def _newest_run(self):
        try:
            return newest_run(self.PRODUCT,
                              self._run_hours,
                              limiter=self._limiter)
        except RateLimited:
            raise
        except (ValueError, KeyError, StopIteration) as e:
            # the run is confirmed when its plots are downloaded
            logger.debug(f'Newest run unknown ({e}), guessing from clock')
            now = datetime.datetime.now(datetime.timezone.utc)
            return floor_to_run_hour(now.replace(tzinfo=None),
                                     self._run_hours)

    def _ordered(self, priority):
        stations = [self._stations[n] for n in priority if n in self._stations]
        seen = {s.name for s in stations}
        return stations + [
            s for s in self._stations.values() if s.name not in seen
        ]

    def _update_station(self, station, newest):
        ready = station.ready
        if ready and ready.base_time >= newest:
            return
        if time.monotonic() < station.retry_after:
            return
        # without any plots, the previous run is better than nothing
        candidates = [newest] if ready else [
            newest, previous_run(newest, self._run_hours)
        ]
        for base_time in candidates:
            if time.monotonic() < self._run_retry_after.get(base_time, 0):
                continue
            if self._fetch(station, base_time):
                self._confirmed_runs.add(base_time)
                return
            station.retry_after = time.monotonic() + self._retry_delay
            if base_time not in self._confirmed_runs:
                failures = self._run_failures.get(base_time, 0) + 1
                if failures >= self._failures_until_wait:
                    # most likely the run is not published yet
                    self._run_retry_after[base_time] = (time.monotonic() +
                                                        self._retry_delay)
                    failures = 0
                self._run_failures[base_time] = failures

    def _fetch(self, station, base_time):
        paths = [self._plot_path(station, base_time, e) for e in ALL_EPSGRAM]
        for eps_type, path in zip(ALL_EPSGRAM, paths):
            if is_png(path):
                continue
            try:
                href = self._plot_link(station, base_time, eps_type)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                download_png(href, path)
            except RateLimited:
                raise
            except (ValueError, KeyError, TypeError) as e:
                logger.debug(f'{station.name} {eps_type} '
                             f'{base_time:%Y-%m-%d %H}: {e}')
                return False

        with self._state_lock:
            if station.ready is None and station.broadcasted_base_time is None:
                # first set after start-up: don't resend to subscribers
                station.broadcasted_base_time = base_time
            station.ready = PlotSet(base_time, tuple(paths))
        logger.info(f'{station.name}: plots ready for run '
                    f'{base_time:%Y-%m-%d %H} UTC')
        self._cleanup(station, keep=base_time)
        return True

    def _plot_link(self, station, base_time, eps_type):
        # api_name may already be URL-encoded, so the query is built by hand
        link = (f'products/{self.PRODUCT}/?epsgram={eps_type}'
                f'&base_time={base_time.strftime(TIME_FORMAT)}'
                f'&station_name={station.api_name}'
                f'&lat={station.lat}&lon={station.lon}')
        self._limiter.wait()
        return get_json(link)['data']['link']['href']

    def _run_dir(self, base_time):
        return os.path.join(self._data_dir, f'{base_time:%Y%m%d%H}')

    def _plot_path(self, station, base_time, eps_type):
        return os.path.join(self._run_dir(base_time),
                            f'{station.name}_{eps_type}.png')

    def _cleanup(self, station, keep):
        if not os.path.isdir(self._data_dir):
            return
        keep_dir = os.path.basename(self._run_dir(keep))
        for run_dir in os.listdir(self._data_dir):
            if run_dir == keep_dir:
                continue
            path = os.path.join(self._data_dir, run_dir)
            for eps_type in ALL_EPSGRAM:
                plot = os.path.join(path, f'{station.name}_{eps_type}.png')
                if os.path.exists(plot):
                    os.remove(plot)
            if os.path.isdir(path) and not os.listdir(path):
                os.rmdir(path)
