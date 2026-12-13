import datetime
import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, field

from PIL import Image, ImageDraw, ImageFont

from constants import TIME_FORMAT
from logger_config import logger
from opencharts import (RateLimited, RateLimiter, get_json, download_png,
                        is_png, newest_run, previous_run)
from video import frames_to_mp4, grid


@dataclass(frozen=True)
class MapProduct:
    key: str
    label: str
    product: str
    params: dict = field(default_factory=dict)
    # short text drawn on the map, e.g. the threshold of a probability
    badge: str = None


@dataclass(frozen=True)
class MapVideo:
    """One video with all products of a run side by side."""
    base_time: datetime.datetime
    path: str
    width: int
    height: int
    duration: int

    @property
    def filename(self):
        return os.path.basename(self.path)


class EcmwfMaps:
    """Turns Opencharts map products into one video per run.

    Every frame of the video is a grid of all products at the same step,
    arranged as in `layout`, so they play in sync. Each map is cropped to
    the map and its legend; a header above the grid shows lead time, valid
    time and run.

    `refresh()` is blocking and meant to run in a background thread. It
    looks for the newest complete 00/12 UTC run and downloads its frames.
    Frames are stored on disk as they arrive, so a pass that fails half way
    only fetches the missing frames on the next pass, also across restarts
    of the bot. Once all frames are on disk the video is encoded and the
    frames are deleted.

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
        self._first_step = config.get('first_step', 0)
        self._step_interval = config['step_interval']
        self._last_step = config['last_step']
        self._fps = config.get('fps', 4)
        self._panel_width = config.get('panel_width', 640)
        self.products = [MapProduct(**p) for p in config['products']]
        self.layout = self._check_layout(
            config.get('layout', [[p.key for p in self.products]]))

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
        self._file_id = None

    def _check_layout(self, layout):
        keys = [p.key for p in self.products]
        cells = [cell for row in layout for cell in row]
        unknown = set(cells) - set(keys)
        if unknown:
            raise ValueError(f'Unknown products in layout: {sorted(unknown)}')
        missing = set(keys) - set(cells)
        if missing:
            raise ValueError(f'Products missing in layout: {sorted(missing)}')
        return layout

    # ---- state shared with the bot (thread safe) ----

    def latest_video(self):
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

    def file_id(self, video):
        with self._state_lock:
            if self._ready is video:
                return self._file_id
            return None

    def remember_file_id(self, video, file_id):
        with self._state_lock:
            if self._ready is video:
                self._file_id = file_id

    def caption(self, video):
        labels = {p.key: p.label for p in self.products}
        rows = [
            ' | '.join(labels[cell] for cell in row) for row in self.layout
        ]
        return '\n'.join(
            [f'{self.name} · run {video.base_time:%a %d %b %Y %H} UTC'] + rows)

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
        ready = self.latest_video()
        base_time = self._latest_complete_run(
            known_complete=ready.base_time if ready else None)
        if base_time is None:
            logger.debug('No complete map run available')
            return
        if ready and ready.base_time >= base_time:
            return

        logger.info(f'{self.name}: building map video for run '
                    f'{base_time:%Y-%m-%d %H} UTC')
        video = self._build_video(base_time, should_stop)
        if video is None:
            logger.info(f'{self.name}: map video incomplete, '
                        'retrying missing frames later')
            return

        with self._state_lock:
            if self._ready is None and self._broadcasted_base_time is None:
                # first video after start-up: don't resend to subscribers
                self._broadcasted_base_time = base_time
            self._ready = video
            self._file_id = None
        logger.info(f'{self.name}: map video ready for run '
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
                logger.debug(f'{product.key} not complete for '
                             f'{base_time:%Y-%m-%d %H} UTC')
                self._incomplete_until[base_time] = (
                    time.monotonic() + self._incomplete_retry_delay)
                return False
        self._complete_runs.add(base_time)
        return True

    @property
    def steps(self):
        """Steps of the video, the same for all products."""
        return list(
            range(self._first_step, self._last_step + 1, self._step_interval))

    def _run_dir(self, base_time):
        return os.path.join(self._data_dir, f'{base_time:%Y%m%d%H}')

    def _frame_path(self, product, base_time, step):
        return os.path.join(self._run_dir(base_time), product.key,
                            f'{step:03d}.png')

    def _video_path(self, base_time):
        return os.path.join(self._run_dir(base_time),
                            f'{self.key}_{base_time:%Y%m%d%H}.mp4')

    def _build_video(self, base_time, should_stop):
        video_path = self._video_path(base_time)
        meta_path = f'{video_path}.json'
        if os.path.exists(video_path) and os.path.exists(meta_path):
            with open(meta_path) as f:
                return MapVideo(base_time=base_time,
                                path=video_path,
                                **json.load(f))

        if not self._download_frames(base_time, should_stop):
            return None

        frames = (self._grid_frame(base_time, step) for step in self.steps)
        width, height = frames_to_mp4(frames, video_path, fps=self._fps)
        meta = dict(width=width,
                    height=height,
                    duration=max(1, round(len(self.steps) / self._fps)))
        with open(meta_path, 'w') as f:
            json.dump(meta, f)
        self._remove_frames(base_time)
        return MapVideo(base_time=base_time, path=video_path, **meta)

    def _download_frames(self, base_time, should_stop):
        """Fetch missing frames, True once all of them are on disk."""
        missing = [(product, step, self._frame_path(product, base_time, step))
                   for step in self.steps for product in self.products]
        missing = [m for m in missing if not is_png(m[2])]
        if not missing:
            return True

        logger.info(f'{self.name}: fetching {len(missing)} of '
                    f'{len(self.steps) * len(self.products)} frames')
        failures = 0
        for product, step, path in missing:
            if should_stop():
                logger.info(f'{self.name}: map pass interrupted')
                return False
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                self._download_frame(product, base_time, step, path)
            except RateLimited:
                raise
            except ValueError as e:
                logger.debug(f'{product.key} step {step}: {e}')
                failures += 1
                if failures >= self._max_failures:
                    logger.info(f'{self.name}: too many failures, '
                                'stopping this pass')
                    break

        still_missing = sum(not is_png(path) for _, _, path in missing)
        if still_missing:
            logger.info(f'{self.name}: {still_missing} frames still missing')
            return False
        return True

    def _grid_frame(self, base_time, step):
        products = {p.key: p for p in self.products}
        rows = [[self._panel(products[cell], base_time, step) for cell in row]
                for row in self.layout]
        # all cells as high as the highest map, maps keep their aspect ratio
        cell_h = max(p.height for row in rows for p in row)
        maps = grid(rows, (self._panel_width, cell_h),
                    row_gap=round(self._panel_width * 0.04))
        header = self._header(base_time, step, maps.width)
        frame = Image.new('RGB', (maps.width, header.height + maps.height),
                          'white')
        frame.paste(header, (0, 0))
        frame.paste(maps, (0, header.height))
        return frame

    def _panel(self, product, base_time, step):
        with Image.open(self._frame_path(product, base_time, step)) as img:
            # crop the palette image first, only the crop is converted to RGB
            panel = crop_to_map(img).convert('RGB')
        w = self._panel_width
        panel = panel.resize((w, round(panel.height * w / panel.width)),
                             Image.LANCZOS)
        if product.badge:
            draw_badge(panel, product.badge)
        return panel

    def _header(self, base_time, step, width):
        h = max(12, round(self._panel_width * 0.05))
        header = Image.new('RGB', (width, h), 'white')
        draw = ImageDraw.Draw(header)
        valid_time = base_time + datetime.timedelta(hours=step)
        big = ImageFont.load_default(size=round(h * 0.6))
        small = ImageFont.load_default(size=round(h * 0.4))
        pad = round(h * 0.3)
        draw.text((pad, h / 2),
                  f'{self.name}   +{step}h   {valid_time:%a %d %b %Y %H} UTC',
                  fill='black',
                  font=big,
                  anchor='lm')
        draw.text((width - pad, h / 2),
                  f'run {base_time:%a %d %b %Y %H} UTC',
                  fill='dimgray',
                  font=small,
                  anchor='rm')
        return header

    def _remove_frames(self, base_time):
        # everything in the run folder except the video
        run_dir = self._run_dir(base_time)
        video_path = self._video_path(base_time)
        for entry in os.listdir(run_dir):
            path = os.path.join(run_dir, entry)
            if path in (video_path, f'{video_path}.json'):
                continue
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.remove(path)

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
            raise ValueError(f'No link for {product.key} step {step}')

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


def crop_to_map(img, gap=10, threshold=245):
    """Crop an Opencharts image to its map and legend.

    The image is made of blocks separated by white rows: title, subtitle,
    map, legend and the footer with copyright and logo. The map is the
    highest block; everything from it down to the footer is kept, as wide
    as the map. An image
    that does not look like this is returned unchanged.
    """
    mask = img.convert('L').point(lambda v: 255 if v < threshold else 0)
    _, rows = mask.getprojection()
    blocks, start, white = [], None, 0
    for y, dark in enumerate(rows):
        if dark:
            if start is None:
                start = y
            end, white = y, 0
        elif start is not None:
            white += 1
            if white >= gap:
                blocks.append((start, end))
                start = None
    if start is not None:
        blocks.append((start, end))

    if len(blocks) < 3:
        return img
    map_index = max(range(len(blocks)),
                    key=lambda i: blocks[i][1] - blocks[i][0])
    if map_index >= len(blocks) - 2:
        # nothing between the map and the footer: no legend
        return img
    top, bottom = blocks[map_index][0], blocks[-2][1]
    # left and right edge of the map, the legend is narrower
    columns, _ = mask.crop(
        (0, top, img.width, blocks[map_index][1] + 1)).getprojection()
    left = columns.index(1)
    right = len(columns) - columns[::-1].index(1)
    margin = gap // 2
    return img.crop(
        (max(0, left - margin), max(0, top - margin),
         min(img.width, right + margin), min(img.height, bottom + margin + 1)))


def draw_badge(panel, text):
    """Draw `text` in a box at the top left of a cropped map."""
    w, h = panel.size
    draw = ImageDraw.Draw(panel)
    font = ImageFont.load_default(size=max(8, round(w * 0.04)))
    pad = max(2, round(w * 0.008))
    x, y = round(w * 0.01) + pad, round(w * 0.01) + pad
    left, top, right, bottom = draw.textbbox((x, y), text, font=font)
    draw.rounded_rectangle((left - pad, top - pad, right + pad, bottom + pad),
                           radius=pad,
                           fill='white',
                           outline='black',
                           width=max(1, round(w * 0.002)))
    draw.text((x, y), text, fill='black', font=font)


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
