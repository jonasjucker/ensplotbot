import datetime
import io
import os
import sys

import pytest
from PIL import Image

# Add the parent directory to the sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from constants import TIME_FORMAT
from ecmwf_maps import EcmwfMaps, load_map_sets
from opencharts import RateLimiter

CONFIG = {
    'key':
    'central_europe',
    'name':
    'Central Europe',
    'projection':
    'opencharts_central_europe',
    'run_hours': [0, 12],
    'step_interval':
    6,
    'last_step':
    24,
    'fps':
    4,
    'video_width':
    40,
    'products': [
        {
            'key': 't500',
            'label': '500 hPa temperature',
            'product': 'medium-t-z',
            'first_step': 0,
            'params': {
                'level': 500
            }
        },
        {
            'key': 'snowfall',
            'label': 'Snowfall',
            'product': 'medium-snowfall',
            'first_step': 6
        },
    ],
}

RUN_00 = datetime.datetime(2026, 12, 6, 0)
RUN_12_PREV = datetime.datetime(2026, 12, 5, 12)


def png_bytes(size=(41, 31)):
    buffer = io.BytesIO()
    Image.new('RGB', size, (200, 30, 30)).save(buffer, format='PNG')
    return buffer.getvalue()


class FakeResponse:

    def __init__(self, status_code=200, json_data=None, content=b''):
        self.status_code = status_code
        self.ok = status_code < 400
        self._json = json_data
        self.content = content

    def json(self):
        return self._json


class FakeApi:
    """Minimal stand-in for the Opencharts API."""

    def __init__(self, newest='2026-12-06T06:00:00Z', complete_runs=None):
        self.newest = newest
        self.complete_runs = complete_runs or {RUN_00, RUN_12_PREV}
        self.fail_steps = set()  # (product, step) answering 500
        self.rate_limited = False
        self.calls = []

    def get(self, url, params=None, timeout=None):
        params = params or {}
        self.calls.append((url, dict(params)))
        if self.rate_limited and '/opencharts-api/' in url:
            return FakeResponse(429, {'message': 'Too many requests'})
        if '/schema/' in url:
            product = params['product']
            return FakeResponse(
                json_data={
                    'paths': {
                        f'/products/{product}/': {
                            'get': {
                                'parameters': [{
                                    'name': 'format',
                                    'schema': {
                                        'default': 'png'
                                    }
                                }, {
                                    'name': 'base_time',
                                    'schema': {
                                        'default': self.newest
                                    }
                                }]
                            }
                        }
                    }
                })
        if '/products/' in url:
            product = url.rstrip('/').split('/')[-1]
            base_time = datetime.datetime.strptime(params['base_time'],
                                                   TIME_FORMAT)
            step = int(params['step'])
            if (base_time not in self.complete_runs
                    or (product, step) in self.fail_steps):
                return FakeResponse(404, {'error': ['not available']})
            href = f'https://charts.ecmwf.int/content/{product}-{step}.png'
            return FakeResponse(json_data={'data': {'link': {'href': href}}})
        if '/content/' in url:
            return FakeResponse(content=png_bytes())
        raise AssertionError(f'unexpected url {url}')

    def frame_requests(self):
        return [(url, p.get('step')) for url, p in self.calls
                if '/products/' in url]


@pytest.fixture
def api(monkeypatch):
    fake = FakeApi()
    monkeypatch.setattr('opencharts.requests.get', fake.get)
    return fake


@pytest.fixture
def maps(tmp_path):
    return EcmwfMaps(CONFIG,
                     data_dir=str(tmp_path / 'maps'),
                     limiter=RateLimiter(min_interval=0),
                     frame_attempts=1)


def test_steps(maps):
    t500, snowfall = maps.products
    assert maps.steps(t500) == [0, 6, 12, 18, 24]
    assert maps.steps(snowfall) == [6, 12, 18, 24]


@pytest.mark.parametrize('hour, expected', [(0, 0), (6, 0), (11, 0), (12, 12),
                                            (18, 12), (23, 12)])
def test_floor_to_run_hour(maps, hour, expected):
    base_time = datetime.datetime(2026, 12, 6, hour, 30)
    assert maps._floor_to_run_hour(base_time).hour == expected


def test_newest_run_rounds_06_to_00(maps, api):
    assert maps._newest_run() == RUN_00


def test_previous_run(maps):
    assert maps._previous_run(RUN_00) == RUN_12_PREV


def test_frame_link_passes_product_params(maps, api):
    maps._frame_link(maps.products[0], RUN_00, 6)
    url, params = api.calls[-1]
    assert url.endswith('/products/medium-t-z/')
    assert params == {
        'level': 500,
        'projection': 'opencharts_central_europe',
        'base_time': '2026-12-06T00:00:00Z',
        'step': 6,
    }


def test_latest_complete_run_falls_back_to_previous(maps, api):
    api.complete_runs = {RUN_12_PREV}
    assert maps._latest_complete_run() == RUN_12_PREV


def test_latest_complete_run_none(maps, api):
    api.complete_runs = set()
    assert maps._latest_complete_run() is None


def test_refresh_builds_all_videos(maps, api):
    maps.refresh()
    video_set = maps.latest_videos()
    assert video_set is not None
    assert video_set.base_time == RUN_00
    assert [v.key for v in video_set.videos] == ['t500', 'snowfall']
    for video in video_set.videos:
        assert os.path.getsize(video.path) > 0
        assert (video.width, video.height) == (40, 30)
        # frames are removed once the video is encoded
        assert not os.path.exists(
            os.path.join(os.path.dirname(video.path), video.key))


def test_first_set_after_startup_is_not_broadcast(maps, api):
    maps.refresh()
    assert maps.latest_videos() is not None
    assert maps.pending_broadcast() is None


def test_new_run_is_broadcast_once(maps, api):
    api.complete_runs = {RUN_12_PREV}
    maps.refresh()
    assert maps.latest_videos().base_time == RUN_12_PREV

    api.complete_runs = {RUN_00, RUN_12_PREV}
    maps.refresh()
    pending = maps.pending_broadcast()
    assert pending is not None and pending.base_time == RUN_00

    maps.mark_broadcasted(pending.base_time)
    assert maps.pending_broadcast() is None


def test_old_run_is_removed_after_new_run(maps, api):
    api.complete_runs = {RUN_12_PREV}
    maps.refresh()
    old_dir = os.path.dirname(maps.latest_videos().videos[0].path)
    api.complete_runs = {RUN_00, RUN_12_PREV}
    maps.refresh()
    assert not os.path.exists(old_dir)


def test_only_missing_frames_are_fetched_again(maps, api):
    api.fail_steps = {('medium-t-z', 12)}
    maps.refresh()
    assert maps.latest_videos() is None

    api.calls.clear()
    api.fail_steps = set()
    maps.refresh()
    assert maps.latest_videos() is not None

    t500_steps = [
        step for url, step in api.frame_requests() if 'medium-t-z' in url
    ]
    # completeness check (+24h) and the one missing frame, nothing else
    assert sorted(t500_steps) == [12, 24]


def test_incomplete_product_keeps_previous_set(maps, api):
    api.complete_runs = {RUN_12_PREV}
    maps.refresh()
    api.complete_runs = {RUN_00, RUN_12_PREV}
    api.fail_steps = {('medium-snowfall', 18)}
    maps.refresh()
    assert maps.latest_videos().base_time == RUN_12_PREV


def test_rate_limit_pauses_requests(maps, api):
    api.rate_limited = True
    maps.refresh()
    assert maps.latest_videos() is None

    calls = len(api.calls)
    api.rate_limited = False
    maps.refresh()  # still in cooldown, no request at all
    assert len(api.calls) == calls

    maps._limiter.resume()
    maps.refresh()
    assert maps.latest_videos() is not None


def test_rate_limit_during_download_stops_pass(maps, api, monkeypatch):
    original = api.get

    def limited_after_some_calls(url, params=None, timeout=None):
        if len(api.calls) >= 5:
            api.rate_limited = True
        return original(url, params, timeout)

    monkeypatch.setattr('opencharts.requests.get', limited_after_some_calls)
    maps.refresh()
    assert maps.latest_videos() is None
    # nothing is requested after the 429
    assert len(api.calls) == 6


def test_no_refresh_when_newest_run_is_ready(maps, api):
    maps.refresh()
    api.calls.clear()
    maps.refresh()
    # only the schema request
    assert len(api.calls) == 1


def test_existing_video_is_reused_after_restart(maps, api, tmp_path):
    maps.refresh()
    restarted = EcmwfMaps(CONFIG,
                          data_dir=str(tmp_path / 'maps'),
                          limiter=RateLimiter(min_interval=0))
    api.calls.clear()
    restarted.refresh()
    assert restarted.latest_videos() is not None
    # only completeness checks (+24h), no frame is downloaded again
    assert {step for _, step in api.frame_requests()} == {24}


def test_file_id_cache_reset_with_new_run(maps, api):
    api.complete_runs = {RUN_12_PREV}
    maps.refresh()
    path = maps.latest_videos().videos[0].path
    maps.remember_file_id(path, 'abc')
    assert maps.file_id(path) == 'abc'
    api.complete_runs = {RUN_00, RUN_12_PREV}
    maps.refresh()
    assert maps.file_id(path) is None


def test_caption(maps, api):
    maps.refresh()
    video_set = maps.latest_videos()
    assert video_set.caption(
        video_set.videos[0], maps.name
    ) == '500 hPa temperature\nCentral Europe · run Sun 06 Dec 2026 00 UTC'


def test_load_map_sets(tmp_path):
    config = {
        k: v
        for k, v in CONFIG.items() if k not in ('key', 'name', 'projection')
    }
    config['regions'] = [{
        'key': 'central_europe',
        'name': 'Central Europe',
        'projection': 'opencharts_central_europe'
    }, {
        'key': 'europe',
        'name': 'Europe',
        'projection': 'opencharts_europe'
    }]
    central, europe = load_map_sets(config, data_dir=str(tmp_path))
    assert (central.name, europe.name) == ('Central Europe', 'Europe')
    assert europe._projection == 'opencharts_europe'
    assert europe.products == central.products
    # separate folders, one shared rate limit
    assert central._data_dir != europe._data_dir
    assert central._limiter is europe._limiter


def test_rate_limit_pauses_other_regions(tmp_path, api):
    limiter = RateLimiter(min_interval=0)
    central = EcmwfMaps(CONFIG, data_dir=str(tmp_path / 'a'), limiter=limiter)
    europe = EcmwfMaps({
        **CONFIG, 'key': 'europe',
        'name': 'Europe'
    },
                       data_dir=str(tmp_path / 'b'),
                       limiter=limiter)
    api.rate_limited = True
    central.refresh()
    api.rate_limited = False
    calls = len(api.calls)
    europe.refresh()
    assert len(api.calls) == calls
