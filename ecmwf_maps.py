import datetime
import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, field

from constants import TIME_FORMAT
from logger_config import logger
from opencharts import (RateLimited, RateLimiter, get_json, download_png,
                        is_png, newest_run, previous_run)
from video import frames_to_mp4


@dataclass(frozen=True)
class MapProduct:
    key: str
    label: str
    product: str
    first_step: int = 0
    params: dict = field(default_factory=dict)


@dataclass(frozen=True)
class MapVideo:
    key: str
    label: str
    path: str
    width: int
    height: int
    duration: int


@dataclass(frozen=True)
class MapVideoSet:
    base_time: datetime.datetime
    videos: tuple

    def caption(self, video, name):
        return f'{video.label}\n{name} · run {self.base_time:%a %d %b %Y %H} UTC'


class EcmwfMaps:
    """Turns Opencharts map products into one video per product.

    `refresh()` is blocking and meant to run in a background thread. It
    looks for the newest complete 00/12 UTC run and downloads its frames.
    Frames are stored on disk as they arrive, so a pass that fails half way
    only fetches the missing frames on the next pass, also across restarts
    of the bot. Once all frames of a product are on disk the video is
    encoded and the frames are deleted.

    API requests go through a `RateLimiter`; on a 429 the pass stops at
    once and the limiter pauses all map requests for a while.
    """

    def __init__(self,
                 config,
                 data_dir='maps',
                 frame_attempts=2,
                 max_failures_per_pass=8,
                 limiter=None,
                 incomplete_retry_delay=300):
        self.key = config['key']
        self.name = config['name']
        self._projection = config['projection']
        self._run_hours = sorted(config.get('run_hours', [0, 12]))
        self._step_interval = config['step_interval']
        self._last_step = config['last_step']
        self._fps = config.get('fps', 4)
        self._video_width = config.get('video_width')
        self.products = [MapProduct(**p) for p in config['products']]

        self._data_dir = data_dir
        self._limiter = limiter if limiter is not None else RateLimiter()
        self._incomplete_retry_delay = incomplete_retry_delay
        self._complete_runs = set()
        # run -> time.monotonic() before which it is not checked again
        self._incomplete_until = {}
        self._frame_attempts = frame_attempts
        self._max_failures = max_failures_per_pass

        self._refresh_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._ready = None
        self._broadcasted_base_time = None
        self._file_ids = {}

    # ---- state shared with the bot (thread safe) ----

    def latest_videos(self):
        with self._state_lock:
            return self._ready

    def pending_broadcast(self):
        with self._state_lock:
            if self._ready and self._ready.base_time != self._broadcasted_base_time:
                return self._ready
            return None

    def mark_broadcasted(self, base_time):
        with self._state_lock:
            self._broadcasted_base_time = base_time

    def file_id(self, path):
        with self._state_lock:
            return self._file_ids.get(path)

    def remember_file_id(self, path, file_id):
        with self._state_lock:
            self._file_ids[path] = file_id

    @property
    def is_refreshing(self):
        return self._refresh_lock.locked()

    # ---- refresh (runs in a background thread) ----

    def refresh(self, should_stop=None):
        """Build the newest complete run, as far as possible.

        `should_stop` is checked between frames: when it returns True the
        pass ends early (e.g. to fetch meteograms someone is waiting for)
        and continues with the missing frames next time.
        """
        if not self._refresh_lock.acquire(blocking=False):
            logger.debug('Map refresh already running')
            return
        try:
            if self._limiter.paused:
                logger.debug('Map refresh paused after rate limit')
                return
            self._refresh(should_stop or (lambda: False))
        except RateLimited as e:
            self._limiter.pause()
            logger.warning(
                f'{e}, pausing map requests for {self._limiter.cooldown}s')
        except Exception as e:
            logger.warning(f'Map refresh failed: {e}')
        finally:
            self._refresh_lock.release()

    def _refresh(self, should_stop):
        ready = self.latest_videos()
        base_time = self._latest_complete_run(
            known_complete=ready.base_time if ready else None)
        if base_time is None:
            logger.debug('No complete map run available')
            return
        if ready and ready.base_time >= base_time:
            return

        logger.info(f'{self.name}: building map videos for run '
                    f'{base_time:%Y-%m-%d %H} UTC')
        videos = []
        for product in self.products:
            video = self._build_product(product, base_time, should_stop)
            if video is None:
                break
            videos.append(video)

        if len(videos) < len(self.products):
            logger.info(f'{self.name}: map videos incomplete, '
                        'retrying missing frames later')
            return

        with self._state_lock:
            if self._ready is None and self._broadcasted_base_time is None:
                # first set after start-up: don't resend to subscribers
                self._broadcasted_base_time = base_time
            self._ready = MapVideoSet(base_time, tuple(videos))
            self._file_ids = {}
        logger.info(f'{self.name}: map videos ready for run '
                    f'{base_time:%Y-%m-%d %H} UTC')
        self._cleanup(keep=base_time)

    def _latest_complete_run(self, known_complete=None):
        newest = self._newest_run()
        previous = previous_run(newest, self._run_hours)
        for candidate in (newest, previous):
            if candidate == known_complete or self._run_complete(candidate):
                return candidate
        return None

    def _newest_run(self):
        return newest_run(self.products[0].product,
                          self._run_hours,
                          limiter=self._limiter)

    def _run_complete(self, base_time):
        if base_time in self._complete_runs:
            return True
        if time.monotonic() < self._incomplete_until.get(base_time, 0):
            return False
        for product in self.products:
            try:
                self._frame_link(product, base_time, self._last_step)
            except RateLimited:
                raise
            except ValueError:
                logger.debug(f'{product.product} not complete for '
                             f'{base_time:%Y-%m-%d %H} UTC')
                self._incomplete_until[base_time] = (
                    time.monotonic() + self._incomplete_retry_delay)
                return False
        self._complete_runs.add(base_time)
        return True

    def steps(self, product):
        return list(
            range(product.first_step, self._last_step + 1,
                  self._step_interval))

    def _run_dir(self, base_time):
        return os.path.join(self._data_dir, f'{base_time:%Y%m%d%H}')

    def _frame_path(self, product, base_time, step):
        return os.path.join(self._run_dir(base_time), product.key,
                            f'{step:03d}.png')

    def _video_path(self, product, base_time):
        return os.path.join(self._run_dir(base_time), f'{product.key}.mp4')

    def _build_product(self, product, base_time, should_stop):
        video_path = self._video_path(product, base_time)
        meta_path = f'{video_path}.json'
        if os.path.exists(video_path) and os.path.exists(meta_path):
            with open(meta_path) as f:
                return MapVideo(**json.load(f))

        steps = self.steps(product)
        frames = [self._frame_path(product, base_time, s) for s in steps]
        missing = [(s, p) for s, p in zip(steps, frames) if not is_png(p)]

        if missing:
            logger.info(f'{product.label}: fetching {len(missing)} of '
                        f'{len(frames)} frames')
            os.makedirs(os.path.dirname(frames[0]), exist_ok=True)
            failures = 0
            for step, path in missing:
                if should_stop():
                    logger.info(f'{self.name}: map pass interrupted')
                    return None
                try:
                    self._download_frame(product, base_time, step, path)
                except RateLimited:
                    raise
                except ValueError as e:
                    logger.debug(f'{product.product} step {step}: {e}')
                    failures += 1
                    if failures >= self._max_failures:
                        logger.info(f'{product.label}: too many failures, '
                                    'stopping this pass')
                        break

            still_missing = sum(not is_png(p) for p in frames)
            if still_missing:
                logger.info(f'{product.label}: {still_missing} of '
                            f'{len(frames)} frames still missing')
                return None

        width, height = frames_to_mp4(frames,
                                      video_path,
                                      fps=self._fps,
                                      width=self._video_width)
        video = MapVideo(key=product.key,
                         label=product.label,
                         path=video_path,
                         width=width,
                         height=height,
                         duration=max(1, round(len(frames) / self._fps)))
        with open(meta_path, 'w') as f:
            json.dump(video.__dict__, f)
        shutil.rmtree(os.path.dirname(frames[0]), ignore_errors=True)
        return video

    def _download_frame(self, product, base_time, step, path):
        last_error = None
        for attempt in range(self._frame_attempts):
            if attempt:
                time.sleep(2)
            try:
                href = self._frame_link(product, base_time, step)
                # the image itself is static content, not rate-limited
                download_png(href, path)
                return
            except RateLimited:
                raise
            except ValueError as e:
                last_error = e
        raise ValueError(f'Download failed: {last_error}')

    def _frame_link(self, product, base_time, step):
        params = {
            **product.params,
            'projection': self._projection,
            'base_time': base_time.strftime(TIME_FORMAT),
            'step': step,
        }
        data = self._get_json(f'products/{product.product}/', params)
        try:
            return data['data']['link']['href']
        except (KeyError, TypeError):
            raise ValueError(f'No link for {product.product} step {step}')

    def _get_json(self, link, params):
        self._limiter.wait()
        return get_json(link, params)

    def _cleanup(self, keep):
        if not os.path.isdir(self._data_dir):
            return
        keep_dir = os.path.basename(self._run_dir(keep))
        for entry in os.listdir(self._data_dir):
            if entry != keep_dir:
                shutil.rmtree(os.path.join(self._data_dir, entry),
                              ignore_errors=True)


def load_map_sets(config, data_dir='maps', limiter=None):
    """One EcmwfMaps per region of maps.yaml, all sharing one rate limit."""
    shared = {k: v for k, v in config.items() if k != 'regions'}
    limiter = limiter if limiter is not None else RateLimiter()
    return [
        EcmwfMaps({
            **shared,
            **region
        },
                  data_dir=os.path.join(data_dir, region['key']),
                  limiter=limiter) for region in config['regions']
    ]
