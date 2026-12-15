"""Shared access to the ECMWF Opencharts API."""
import datetime
import json
import os
import threading
import time

import requests

from constants import OPENCHARTS_API_URL, OPENCHARTS_TIMEOUT, TIME_FORMAT
from logger_config import logger

PNG_MAGIC = b'\x89PNG\r\n\x1a\n'


class RateLimited(ValueError):
    """The API answered 429 Too many requests."""


class RateLimiter:
    """Spaces API requests and pauses them after a 429.

    The API allows 14 requests in any 60 seconds and sends no rate-limit
    headers (measured in Dec 2026: the 15th request within a rolling minute
    gets a 429, the block ends once the oldest request is a minute old).
    5 s spacing (12 per minute) held without 429s and leaves a margin.
    One instance is shared by everything that runs in the background, so
    the budget is not exceeded when several map sets are built.
    """

    def __init__(self, min_interval=5, cooldown=60):
        self._min_interval = min_interval
        self._cooldown = cooldown
        self._lock = threading.Lock()
        self._last_request = 0.0
        self._paused_until = 0.0

    @property
    def cooldown(self):
        return self._cooldown

    @property
    def paused(self):
        return time.monotonic() < self._paused_until

    def wait(self):
        with self._lock:
            wait = self._last_request + self._min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()

    def pause(self):
        self._paused_until = time.monotonic() + self._cooldown

    def resume(self):
        self._paused_until = 0.0


def get_json(link, params=None, raise_on_error=True):
    url = f'{OPENCHARTS_API_URL}{link}'
    logger.debug(f'GET {url} {params or ""}')
    try:
        result = requests.get(url, params=params, timeout=OPENCHARTS_TIMEOUT)
    except requests.RequestException as e:
        raise ValueError(f'Request failed for {url}: {e}')
    if result.status_code == 429:
        raise RateLimited(f'Rate limited by {url}')
    if not result.ok and raise_on_error:
        raise ValueError(f'Request failed for {url} {params or ""}')
    try:
        return result.json()
    except json.decoder.JSONDecodeError:
        raise ValueError(f'JSONDecodeError for {url}')


def schema_default(schema, product, parameter):
    """Default value of a query parameter in a product's API schema."""
    parameters = schema['paths'][f'/products/{product}/']['get']['parameters']
    return next(p['schema']['default'] for p in parameters
                if p['name'] == parameter)


def floor_to_run_hour(base_time, run_hours):
    """Latest run at or before `base_time` that starts at one of `run_hours`."""
    base_time = base_time.replace(minute=0, second=0, microsecond=0)
    while base_time.hour not in run_hours:
        base_time -= datetime.timedelta(hours=1)
    return base_time


def previous_run(base_time, run_hours):
    return floor_to_run_hour(base_time - datetime.timedelta(hours=1),
                             run_hours)


# product -> (time.monotonic() of the request, newest base_time)
_newest_cache = {}
NEWEST_RUN_TTL = 300  # [s], new runs appear twice a day


def newest_run(product, run_hours, package='opencharts', limiter=None):
    """Newest run of `product` according to the API schema.

    The answer is cached for NEWEST_RUN_TTL seconds, so frequent checks
    don't use up the API's request budget.
    """
    cached = _newest_cache.get(product)
    if cached and time.monotonic() - cached[0] < NEWEST_RUN_TTL:
        newest = cached[1]
    else:
        if limiter is not None:
            limiter.wait()
        schema = get_json('schema/', {'product': product, 'package': package})
        newest = datetime.datetime.strptime(
            schema_default(schema, product, 'base_time'), TIME_FORMAT)
        _newest_cache[product] = (time.monotonic(), newest)
    return floor_to_run_hour(newest, run_hours)


def download_png(href, path):
    """Download an image and store it at `path`.

    The file is written to a temporary file first and only moved into place
    if it is a valid PNG, so `path` never holds a partial download.
    """
    try:
        image = requests.get(href, timeout=OPENCHARTS_TIMEOUT)
    except requests.RequestException as e:
        raise ValueError(f'Download failed for {href}: {e}')
    if not image.ok or not image.content.startswith(PNG_MAGIC):
        raise ValueError(f'Invalid image from {href}')
    tmp = f'{path}.part'
    with open(tmp, 'wb') as f:
        f.write(image.content)
    os.replace(tmp, path)
    logger.debug(f'image saved in {path}')
    return path


def is_png(path):
    try:
        with open(path, 'rb') as f:
            return f.read(len(PNG_MAGIC)) == PNG_MAGIC
    except OSError:
        return False
