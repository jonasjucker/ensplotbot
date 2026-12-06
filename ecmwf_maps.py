import datetime
import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, field

import requests

from logger_config import logger
from video import frames_to_mp4

PNG_MAGIC = b'\x89PNG\r\n\x1a\n'
TIME_FORMAT = '%Y-%m-%dT%H:%M:%SZ'


class RateLimited(ValueError):
    """The API answered 429 Too many requests."""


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

    The API rate-limits clients (about 12 requests per minute, measured in
    Dec 2026) and answers 429 when exceeded. API requests are therefore
    sequential and spaced by `min_request_interval` seconds; on a 429 the
    pass stops at once and no request is sent during `cooldown` seconds.
    """

    API_URL = 'https://charts.ecmwf.int/opencharts-api/v1/'

    def __init__(self,
                 config,
                 data_dir='maps',
                 request_timeout=60,
                 frame_attempts=2,
                 max_failures_per_pass=8,
                 min_request_interval=6,
                 cooldown=120):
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
        self._min_request_interval = min_request_interval
        self._cooldown = cooldown
        self._last_request = 0.0
        self._cooldown_until = 0.0
        self._timeout = request_timeout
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

    def refresh(self):
        if not self._refresh_lock.acquire(blocking=False):
            logger.debug('Map refresh already running')
            return
        try:
            if time.monotonic() < self._cooldown_until:
                logger.debug('Map refresh paused after rate limit')
                return
            self._refresh()
        except RateLimited as e:
            self._cooldown_until = time.monotonic() + self._cooldown
            logger.warning(f'{e}, pausing map requests for {self._cooldown}s')
        except Exception as e:
            logger.warning(f'Map refresh failed: {e}')
        finally:
            self._refresh_lock.release()

    def _refresh(self):
        ready = self.latest_videos()
        base_time = self._latest_complete_run(
            known_complete=ready.base_time if ready else None)
        if base_time is None:
            logger.debug('No complete map run available')
            return
        if ready and ready.base_time >= base_time:
            return

        logger.info(f'Building map videos for run {base_time:%Y-%m-%d %H} UTC')
        videos = []
        for product in self.products:
            video = self._build_product(product, base_time)
            if video is None:
                break
            videos.append(video)

        if len(videos) < len(self.products):
            logger.info('Map videos incomplete, retrying missing frames later')
            return

        with self._state_lock:
            if self._ready is None and self._broadcasted_base_time is None:
                # first set after start-up: don't resend to subscribers
                self._broadcasted_base_time = base_time
            self._ready = MapVideoSet(base_time, tuple(videos))
            self._file_ids = {}
        logger.info(f'Map videos ready for run {base_time:%Y-%m-%d %H} UTC')
        self._cleanup(keep=base_time)

    def _latest_complete_run(self, known_complete=None):
        newest = self._newest_run()
        previous = self._previous_run(newest)
        for candidate in (newest, previous):
            if candidate == known_complete or self._run_complete(candidate):
                return candidate
        return None

    def _newest_run(self):
        product = self.products[0].product
        schema = self._get_json('schema/', {
            'product': product,
            'package': 'opencharts'
        })
        parameters = schema['paths'][f'/products/{product}/']['get'][
            'parameters']
        default = next(p['schema']['default'] for p in parameters
                       if p['name'] == 'base_time')
        newest = datetime.datetime.strptime(default, TIME_FORMAT)
        return self._floor_to_run_hour(newest)

    def _floor_to_run_hour(self, base_time):
        base_time = base_time.replace(minute=0, second=0, microsecond=0)
        while base_time.hour not in self._run_hours:
            base_time -= datetime.timedelta(hours=1)
        return base_time

    def _previous_run(self, base_time):
        return self._floor_to_run_hour(base_time -
                                       datetime.timedelta(hours=1))

    def _run_complete(self, base_time):
        for product in self.products:
            try:
                self._frame_link(product, base_time, self._last_step)
            except RateLimited:
                raise
            except ValueError:
                logger.debug(f'{product.product} not complete for '
                             f'{base_time:%Y-%m-%d %H} UTC')
                return False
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

    def _build_product(self, product, base_time):
        video_path = self._video_path(product, base_time)
        meta_path = f'{video_path}.json'
        if os.path.exists(video_path) and os.path.exists(meta_path):
            with open(meta_path) as f:
                return MapVideo(**json.load(f))

        steps = self.steps(product)
        frames = [self._frame_path(product, base_time, s) for s in steps]
        missing = [(s, p) for s, p in zip(steps, frames)
                   if not self._frame_ok(p)]

        if missing:
            logger.info(f'{product.label}: fetching {len(missing)} of '
                        f'{len(frames)} frames')
            os.makedirs(os.path.dirname(frames[0]), exist_ok=True)
            failures = 0
            for step, path in missing:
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

            still_missing = sum(not self._frame_ok(p) for p in frames)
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

    @staticmethod
    def _frame_ok(path):
        try:
            with open(path, 'rb') as f:
                return f.read(len(PNG_MAGIC)) == PNG_MAGIC
        except OSError:
            return False

    def _download_frame(self, product, base_time, step, path):
        last_error = None
        for attempt in range(self._frame_attempts):
            if attempt:
                time.sleep(2)
            try:
                href = self._frame_link(product, base_time, step)
                # the image itself is static content, not rate-limited
                image = requests.get(href, timeout=self._timeout)
                if not image.ok or not image.content.startswith(PNG_MAGIC):
                    raise ValueError(f'Invalid image from {href}')
                tmp = f'{path}.part'
                with open(tmp, 'wb') as f:
                    f.write(image.content)
                os.replace(tmp, path)
                return
            except RateLimited:
                raise
            except (ValueError, requests.RequestException) as e:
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

    def _throttle(self):
        wait = self._last_request + self._min_request_interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()

    def _get_json(self, link, params):
        url = f'{self.API_URL}{link}'
        self._throttle()
        try:
            result = requests.get(url, params=params, timeout=self._timeout)
        except requests.RequestException as e:
            raise ValueError(f'Request failed for {url}: {e}')
        if result.status_code == 429:
            raise RateLimited(f'Rate limited by {url}')
        if not result.ok:
            raise ValueError(f'Request failed for {url} {params}')
        try:
            return result.json()
        except json.decoder.JSONDecodeError:
            raise ValueError(f'JSONDecodeError for {url}')

    def _cleanup(self, keep):
        if not os.path.isdir(self._data_dir):
            return
        keep_dir = os.path.basename(self._run_dir(keep))
        for entry in os.listdir(self._data_dir):
            if entry != keep_dir:
                shutil.rmtree(os.path.join(self._data_dir, entry),
                              ignore_errors=True)
