import datetime
import os
import sys
import urllib.parse

import pytest

# Add the parent directory to the sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from constants import ALL_EPSGRAM, TIME_FORMAT
from ecmwf import EcmwfApi
from opencharts import PNG_MAGIC, RateLimiter

RUN_00 = datetime.datetime(2026, 12, 6, 0)
RUN_12_PREV = datetime.datetime(2026, 12, 5, 12)

STATIONS = [
    {
        'name': 'Bern',
        'region': 'Canton Berne',
        'lat': 46.9,
        'lon': 7.4
    },
    {
        'name': 'Basel',
        'region': 'Basilea',
        'lat': 47.5,
        'lon': 7.6
    },
    {
        'name': 'Genève',
        'api_name': 'Gen%C3%A8ve',
        'region': 'Romandie',
        'lat': 46.2,
        'lon': 6.1
    },
]


class FakeResponse:

    def __init__(self, status_code=200, json_data=None, content=b''):
        self.status_code = status_code
        self.ok = status_code < 400
        self._json = json_data
        self.content = content

    def json(self):
        return self._json


class FakeApi:
    """Minimal stand-in for the meteogram part of the Opencharts API."""

    def __init__(self):
        self.newest = '2026-12-06T00:00:00Z'
        self.available_runs = {RUN_00, RUN_12_PREV}
        self.fail = set()  # (station_name, epsgram) answering 500
        self.rate_limited = False
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(url)
        if self.rate_limited and '/opencharts-api/' in url:
            return FakeResponse(429, {'message': 'Too many requests'})
        if '/schema/' in url:
            return FakeResponse(
                json_data={
                    'paths': {
                        '/products/opencharts_meteogram/': {
                            'get': {
                                'parameters': [{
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
            query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            base_time = datetime.datetime.strptime(query['base_time'][0],
                                                   TIME_FORMAT)
            station = query['station_name'][0]
            epsgram = query['epsgram'][0]
            if (base_time not in self.available_runs
                    or (station, epsgram) in self.fail):
                return FakeResponse(404, {'error': ['not available']})
            href = f'https://charts.ecmwf.int/content/{station}-{epsgram}.png'
            return FakeResponse(json_data={'data': {'link': {'href': href}}})
        if '/content/' in url:
            return FakeResponse(content=PNG_MAGIC + b'plot')
        raise AssertionError(f'unexpected url {url}')

    def plot_requests(self, station=None):
        requests = [u for u in self.calls if '/products/' in u]
        if station:
            requests = [u for u in requests if f'station_name={station}' in u]
        return requests


@pytest.fixture
def api(monkeypatch):
    fake = FakeApi()
    monkeypatch.setattr('opencharts.requests.get', fake.get)
    return fake


def wait_retry_delay(ecmwf):
    # as if `retry_delay` seconds had passed
    ecmwf._run_retry_after.clear()
    for station in ecmwf._stations.values():
        station.retry_after = 0


def make_ecmwf(tmp_path):
    return EcmwfApi(STATIONS,
                    data_dir=str(tmp_path / 'plots'),
                    limiter=RateLimiter(min_interval=0))


@pytest.fixture
def ecmwf(tmp_path):
    return make_ecmwf(tmp_path)


def test_no_requests_on_init(api, ecmwf):
    assert api.calls == []
    assert ecmwf.latest_plots('Bern') is None


def test_refresh_downloads_all_plots(api, ecmwf):
    ecmwf.refresh()
    for name in ['Bern', 'Basel', 'Genève']:
        plot_set = ecmwf.latest_plots(name)
        assert plot_set.base_time == RUN_00
        assert len(plot_set.paths) == len(ALL_EPSGRAM)
        for path in plot_set.paths:
            assert os.path.exists(path)
            assert f'{os.sep}2026120600{os.sep}{name}_' in path


def test_url_encoded_api_name_is_kept(api, ecmwf):
    ecmwf.refresh()
    assert api.plot_requests('Gen%C3%A8ve')


def test_one_request_per_plot(api, ecmwf):
    ecmwf.refresh()
    # no separate availability check: one link request per plot
    assert len(api.plot_requests()) == len(STATIONS) * len(ALL_EPSGRAM)


def test_priority_stations_first(api, ecmwf):
    ecmwf.refresh(priority=['Genève'])
    assert 'Gen%C3%A8ve' in api.plot_requests()[0]


def test_only_missing_plots_are_fetched_again(api, ecmwf):
    api.fail = {('Bern', ALL_EPSGRAM[2])}
    # Basel confirms that the run is published, Bern fails on one plot
    ecmwf.refresh(priority=['Basel', 'Bern'])
    assert ecmwf.latest_plots('Basel').base_time == RUN_00
    assert ecmwf.latest_plots('Bern') is None

    api.fail = set()
    api.calls.clear()
    wait_retry_delay(ecmwf)
    ecmwf.refresh()
    assert ecmwf.latest_plots('Bern').base_time == RUN_00
    # the two plots already on disk are not downloaded again
    requests = api.plot_requests('Bern')
    assert len(requests) == 1 and ALL_EPSGRAM[2] in requests[0]


def test_failed_station_waits_before_retry(api, ecmwf):
    api.fail = {('Bern', ALL_EPSGRAM[0])}
    ecmwf.refresh()
    api.calls.clear()
    ecmwf.refresh()
    assert api.plot_requests('Bern') == []


def test_previous_run_when_newest_not_published(api, ecmwf):
    api.available_runs = {RUN_12_PREV}
    ecmwf.refresh()
    assert ecmwf.latest_plots('Bern').base_time == RUN_12_PREV


def test_unpublished_run_is_not_asked_for_every_station(api, ecmwf):
    api.available_runs = {RUN_12_PREV}
    ecmwf.refresh()
    newest = [u for u in api.plot_requests() if '2026-12-06T00' in u]
    # three stations fail, then the run waits
    assert len(newest) == 3
    api.calls.clear()
    for station in ecmwf._stations.values():
        station.retry_after = 0  # only the stations' delay is over
    ecmwf.refresh()
    assert [u for u in api.plot_requests() if '2026-12-06T00' in u] == []


def test_new_run_replaces_previous_set_when_complete(api, ecmwf):
    api.available_runs = {RUN_12_PREV}
    ecmwf.refresh()
    old_paths = ecmwf.latest_plots('Bern').paths

    api.available_runs = {RUN_00, RUN_12_PREV}
    wait_retry_delay(ecmwf)
    ecmwf.refresh()
    assert ecmwf.latest_plots('Bern').base_time == RUN_00
    assert not any(os.path.exists(p) for p in old_paths)


def test_partial_new_run_keeps_previous_set(api, ecmwf):
    api.available_runs = {RUN_12_PREV}
    ecmwf.refresh()
    old = ecmwf.latest_plots('Bern')

    api.available_runs = {RUN_00, RUN_12_PREV}
    api.fail = {('Bern', ALL_EPSGRAM[1])}
    wait_retry_delay(ecmwf)
    ecmwf.refresh()
    assert ecmwf.latest_plots('Bern') == old
    assert all(os.path.exists(p) for p in old.paths)


def test_first_set_after_startup_is_not_broadcast(api, ecmwf):
    ecmwf.refresh()
    assert ecmwf.pending_broadcast('Bern') is None


def test_new_run_is_broadcast_once(api, ecmwf):
    api.available_runs = {RUN_12_PREV}
    ecmwf.refresh()
    api.available_runs = {RUN_00, RUN_12_PREV}
    wait_retry_delay(ecmwf)
    ecmwf.refresh()

    pending = ecmwf.pending_broadcast('Bern')
    assert pending.base_time == RUN_00
    ecmwf.mark_broadcasted('Bern', pending.base_time)
    assert ecmwf.pending_broadcast('Bern') is None


def test_restart_reuses_plots_on_disk(api, ecmwf, tmp_path):
    ecmwf.refresh()
    api.calls.clear()
    restarted = make_ecmwf(tmp_path)
    restarted.refresh()
    assert restarted.latest_plots('Bern').base_time == RUN_00
    assert [u for u in api.calls if '/content/' in u] == []


def test_rate_limit_stops_and_pauses(api, ecmwf):
    api.rate_limited = True
    ecmwf.refresh()
    assert ecmwf._limiter.paused
    calls = len(api.calls)
    api.rate_limited = False
    ecmwf.refresh()
    assert len(api.calls) == calls

    ecmwf._limiter.resume()
    ecmwf.refresh()
    assert ecmwf.latest_plots('Bern') is not None


def test_should_stop_interrupts_between_stations(api, ecmwf):
    stop_after_first = iter([False, True])
    ecmwf.refresh(should_stop=lambda: next(stop_after_first, True))
    ready = [n for n in ['Bern', 'Basel', 'Genève'] if ecmwf.latest_plots(n)]
    assert len(ready) == 1


def test_newest_run_from_clock_when_schema_fails(api, ecmwf, monkeypatch):

    def no_schema(url, params=None, timeout=None):
        if '/schema/' in url:
            return FakeResponse(500, {})
        return api.get(url, params, timeout)

    monkeypatch.setattr('opencharts.requests.get', no_schema)
    newest = ecmwf._newest_run()
    assert newest.hour in (0, 12) and newest.minute == 0


def test_missing_stations(api, ecmwf):
    api.fail = {('Basel', e) for e in ALL_EPSGRAM}
    ecmwf.refresh()
    assert ecmwf.missing_stations(['Bern', 'Basel']) == ['Basel']


def test_one_broken_station_does_not_block_the_others(api, ecmwf):
    api.fail = {('Bern', e) for e in ALL_EPSGRAM}
    ecmwf.refresh(priority=['Bern'])
    assert ecmwf.latest_plots('Bern') is None
    assert ecmwf.latest_plots('Basel').base_time == RUN_00
    assert ecmwf.latest_plots('Genève').base_time == RUN_00
