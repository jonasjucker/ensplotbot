import datetime
import io
import os
import sys

import imageio_ffmpeg
import pytest
from PIL import Image

# Add the parent directory to the sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from constants import TIME_FORMAT
from ecmwf_maps import EcmwfMaps, crop_to_map, load_map_sets
from opencharts import RateLimiter

CONFIG = {
    'key':
    'central_europe',
    'name':
    'Central Europe',
    'projection':
    'opencharts_central_europe',
    'run_hours': [0, 12],
    'first_step':
    6,
    'step_interval':
    6,
    'last_step':
    24,
    'fps':
    4,
    'panel_width':
    20,
    'products': [
        {
            'key': 't500',
            'label': '500 hPa temperature',
            'product': 'medium-t-z',
            'params': {
                'level': 500
            }
        },
        {
            'key': 'snowfall',
            'label': 'Snowfall',
            'product': 'medium-snowfall',
        },
        {
            'key': 'tp_5mm',
            'label': 'P(>5 mm)',
            'product': 'medium-ens-tp',
            'params': {
                'threshold': '0.005'
            },
            'badge': '> 5 mm',
        },
    ],
    'layout': [['t500', 'snowfall'], ['tp_5mm']],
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
                     incomplete_retry_delay=0,
                     frame_attempts=1)


def test_steps_are_shared_by_all_products(maps):
    assert maps.steps == [6, 12, 18, 24]


def test_default_layout_is_one_row(tmp_path):
    config = {k: v for k, v in CONFIG.items() if k != 'layout'}
    maps = EcmwfMaps(config, data_dir=str(tmp_path))
    assert maps.layout == [['t500', 'snowfall', 'tp_5mm']]


@pytest.mark.parametrize('layout', [
    [['t500', 'snowfall']],
    [['t500', 'snowfall', 'tp_5mm', 'unknown']],
])
def test_invalid_layout(tmp_path, layout):
    with pytest.raises(ValueError):
        EcmwfMaps({**CONFIG, 'layout': layout}, data_dir=str(tmp_path))


def test_newest_run_rounds_06_to_00(maps, api):
    assert maps._newest_run() == RUN_00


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


def test_refresh_builds_one_grid_video(maps, api):
    maps.refresh()
    video = maps.latest_video()
    assert video is not None
    assert video.base_time == RUN_00
    assert video.filename == 'central_europe_2026120600.mp4'
    assert os.path.getsize(video.path) > 0
    # 2x2 panels of 20x15 (frames of 41x31 scaled to a width of 20)
    # below a header
    assert video.width == 40 and video.height > 30
    n_frames, _ = imageio_ffmpeg.count_frames_and_secs(video.path)
    assert n_frames == len(maps.steps)
    # frames are removed once the video is encoded
    assert sorted(os.listdir(os.path.dirname(
        video.path))) == [video.filename, f'{video.filename}.json']


def test_all_products_are_fetched_for_each_step(maps, api):
    maps.refresh()
    fetched = {(url.rstrip('/').split('/')[-1], params.get('threshold'),
                params['step'])
               for url, params in api.calls if '/products/' in url}
    expected = {(p, t, s)
                for p, t in [('medium-t-z',
                              None), ('medium-snowfall',
                                      None), ('medium-ens-tp', '0.005')]
                for s in maps.steps}
    assert fetched == expected


def opencharts_like(path, color):
    """Title, map, legend and footer, separated by white rows."""
    img = Image.new('RGB', (200, 180), 'white')
    img.paste('black', (20, 5, 180, 10))  # title
    img.paste(color, (2, 25, 198, 121))  # map
    img.paste('gray', (50, 132, 150, 143))  # legend
    img.paste('black', (5, 160, 195, 171))  # footer
    img.save(path)


def test_crop_to_map(tmp_path):
    path = str(tmp_path / 'frame.png')
    opencharts_like(path, 'red')
    with Image.open(path) as img:
        cropped = crop_to_map(img)
    # map top to legend bottom, with a margin of 5 rows
    assert cropped.size == (200, 128)
    assert cropped.getpixel((100, 5)) == (255, 0, 0)
    assert cropped.getpixel((100, 120)) == (128, 128, 128)


def test_crop_to_map_cuts_side_margins(tmp_path):
    path = str(tmp_path / 'frame.png')
    opencharts_like(path, 'red')
    with Image.open(path) as img:
        img.paste('white', (0, 25, 30, 121))  # map starts at x=30
        img.paste('white', (170, 25, 200, 121))  # and ends at x=170
        cropped = crop_to_map(img)
    assert cropped.size == (140 + 2 * 5, 128)
    assert cropped.getpixel((5, 5)) == (255, 0, 0)


def test_crop_to_map_keeps_other_images():
    img = Image.new('RGB', (40, 30), 'red')
    assert crop_to_map(img) is img


@pytest.fixture
def big_maps(tmp_path):
    maps = EcmwfMaps({**CONFIG, 'panel_width': 100}, data_dir=str(tmp_path))
    colors = {'t500': 'red', 'snowfall': 'blue', 'tp_5mm': 'green'}
    for product in maps.products:
        path = maps._frame_path(product, RUN_00, 6)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        opencharts_like(path, colors[product.key])
    return maps


def test_grid_frame(big_maps):
    frame = big_maps._grid_frame(RUN_00, 6)
    # header of 12, two rows of 64 (128 cropped, scaled by 0.5), gap of 4
    assert frame.size == (200, 12 + 64 + 4 + 64)
    assert frame.getpixel((50, 12 + 30)) == (255, 0, 0)  # t500
    assert frame.getpixel((150, 12 + 30)) == (0, 0, 255)  # snowfall
    assert frame.getpixel((50, 80 + 40))[1] > 100  # tp_5mm
    assert frame.getpixel((150, 80 + 40)) == (255, 255, 255)  # empty


def test_badge_is_drawn_on_its_product_only(big_maps):
    frame = big_maps._grid_frame(RUN_00, 6)
    corner = (0, 0, 40, 15)
    snowfall = frame.crop((100, 12, 200, 76)).crop(corner)
    tp_5mm = frame.crop((0, 80, 100, 144)).crop(corner)
    black = (0, 0, 0)
    assert black not in [c for _, c in snowfall.getcolors(600)]
    assert black in [c for _, c in tp_5mm.getcolors(600)]


def test_header_shows_lead_time(maps):
    header = maps._header(RUN_00, 48, 400)
    assert header.width == 400
    # some text is drawn on the white header
    assert header.getextrema() != ((255, 255), (255, 255), (255, 255))


def test_first_set_after_startup_is_not_broadcast(maps, api):
    maps.refresh()
    assert maps.latest_video() is not None
    assert maps.pending_broadcast() is None


def test_new_run_is_broadcast_once(maps, api):
    api.complete_runs = {RUN_12_PREV}
    maps.refresh()
    assert maps.latest_video().base_time == RUN_12_PREV

    api.complete_runs = {RUN_00, RUN_12_PREV}
    maps.refresh()
    pending = maps.pending_broadcast()
    assert pending is not None and pending.base_time == RUN_00

    maps.mark_broadcasted(pending.base_time)
    assert maps.pending_broadcast() is None


def test_old_run_is_removed_after_new_run(maps, api):
    api.complete_runs = {RUN_12_PREV}
    maps.refresh()
    old_dir = os.path.dirname(maps.latest_video().path)
    api.complete_runs = {RUN_00, RUN_12_PREV}
    maps.refresh()
    assert not os.path.exists(old_dir)


def test_only_missing_frames_are_fetched_again(maps, api):
    api.fail_steps = {('medium-t-z', 12)}
    maps.refresh()
    assert maps.latest_video() is None

    api.calls.clear()
    api.fail_steps = set()
    maps.refresh()
    assert maps.latest_video() is not None

    # only the missing frame: the run is already known to be complete
    assert [(url.split('/')[-2], step)
            for url, step in api.frame_requests()] == [('medium-t-z', 12)]


def test_incomplete_product_keeps_previous_set(maps, api):
    api.complete_runs = {RUN_12_PREV}
    maps.refresh()
    api.complete_runs = {RUN_00, RUN_12_PREV}
    api.fail_steps = {('medium-snowfall', 18)}
    maps.refresh()
    assert maps.latest_video().base_time == RUN_12_PREV


def test_rate_limit_pauses_requests(maps, api):
    api.rate_limited = True
    maps.refresh()
    assert maps.latest_video() is None

    calls = len(api.calls)
    api.rate_limited = False
    maps.refresh()  # still in cooldown, no request at all
    assert len(api.calls) == calls

    maps._limiter.resume()
    maps.refresh()
    assert maps.latest_video() is not None


def test_rate_limit_during_download_stops_pass(maps, api, monkeypatch):
    original = api.get

    answers = []

    def limited_after_some_calls(url, params=None, timeout=None):
        if len(api.calls) >= 5:
            api.rate_limited = True
        response = original(url, params, timeout)
        answers.append(response.status_code)
        return response

    monkeypatch.setattr('opencharts.requests.get', limited_after_some_calls)
    maps.refresh()
    assert maps.latest_video() is None
    # nothing is requested after the first 429
    assert answers.count(429) == 1 and answers[-1] == 429


def test_no_refresh_when_newest_run_is_ready(maps, api):
    maps.refresh()
    api.calls.clear()
    maps.refresh()
    # the newest run is cached, no request at all
    assert api.calls == []


def test_existing_video_is_reused_after_restart(maps, api, tmp_path):
    maps.refresh()
    restarted = EcmwfMaps(CONFIG,
                          data_dir=str(tmp_path / 'maps'),
                          limiter=RateLimiter(min_interval=0))
    api.calls.clear()
    restarted.refresh()
    assert restarted.latest_video() is not None
    # only completeness checks (+24h), no frame is downloaded again
    assert {step for _, step in api.frame_requests()} == {24}


def test_file_id_cache_reset_with_new_run(maps, api):
    api.complete_runs = {RUN_12_PREV}
    maps.refresh()
    old = maps.latest_video()
    maps.remember_file_id(old, 'abc')
    assert maps.file_id(old) == 'abc'
    api.complete_runs = {RUN_00, RUN_12_PREV}
    maps.refresh()
    new = maps.latest_video()
    assert maps.file_id(new) is None
    # an old video never gets the file id of the new one
    maps.remember_file_id(old, 'old')
    assert maps.file_id(new) is None


def test_caption(maps, api):
    maps.refresh()
    assert maps.caption(maps.latest_video()) == (
        'Central Europe · run Sun 06 Dec 2026 00 UTC\n'
        '500 hPa temperature | Snowfall\n'
        'P(>5 mm)')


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
