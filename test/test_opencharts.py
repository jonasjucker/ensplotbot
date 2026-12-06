import os
import sys

import pytest
import requests

# Add the parent directory to the sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from opencharts import (PNG_MAGIC, RateLimited, get_json, schema_default,
                        download_png, is_png)


class FakeResponse:

    def __init__(self, status_code=200, json_data=None, content=b''):
        self.status_code = status_code
        self.ok = status_code < 400
        self._json = json_data
        self.content = content

    def json(self):
        if self._json is None:
            import json
            raise json.decoder.JSONDecodeError('no json', '', 0)
        return self._json


def respond(monkeypatch, response):
    monkeypatch.setattr('opencharts.requests.get',
                        lambda *args, **kwargs: response)


def test_get_json(monkeypatch):
    respond(monkeypatch, FakeResponse(json_data={'a': 1}))
    assert get_json('products/x/') == {'a': 1}


def test_get_json_rate_limited(monkeypatch):
    respond(monkeypatch, FakeResponse(429, {'message': 'Too many requests'}))
    with pytest.raises(RateLimited):
        get_json('products/x/')


def test_get_json_error(monkeypatch):
    respond(monkeypatch, FakeResponse(404, {'error': 'not found'}))
    with pytest.raises(ValueError):
        get_json('products/x/')
    assert get_json('products/x/', raise_on_error=False) == {
        'error': 'not found'
    }


def test_get_json_invalid_json(monkeypatch):
    respond(monkeypatch, FakeResponse(200, None))
    with pytest.raises(ValueError):
        get_json('products/x/')


def test_get_json_connection_error(monkeypatch):

    def fail(*args, **kwargs):
        raise requests.ConnectionError('down')

    monkeypatch.setattr('opencharts.requests.get', fail)
    with pytest.raises(ValueError):
        get_json('products/x/')


def test_schema_default():
    schema = {
        'paths': {
            '/products/p/': {
                'get': {
                    'parameters': [{
                        'name': 'format',
                        'schema': {
                            'default': 'png'
                        }
                    }, {
                        'name': 'base_time',
                        'schema': {
                            'default': '2026-12-06T00:00:00Z'
                        }
                    }]
                }
            }
        }
    }
    assert schema_default(schema, 'p', 'base_time') == '2026-12-06T00:00:00Z'


def test_download_png(monkeypatch, tmp_path):
    respond(monkeypatch, FakeResponse(content=PNG_MAGIC + b'data'))
    path = str(tmp_path / 'a.png')
    assert download_png('https://x/a.png', path) == path
    assert is_png(path)


def test_download_png_invalid_keeps_no_file(monkeypatch, tmp_path):
    respond(monkeypatch, FakeResponse(content=b'<html>error</html>'))
    path = str(tmp_path / 'a.png')
    with pytest.raises(ValueError):
        download_png('https://x/a.png', path)
    assert not os.path.exists(path)
    assert not is_png(path)


import datetime

import opencharts
from opencharts import (floor_to_run_hour, previous_run, newest_run,
                        RateLimiter)


@pytest.mark.parametrize('hour, expected', [(0, 0), (6, 0), (11, 0), (12, 12),
                                            (18, 12), (23, 12)])
def test_floor_to_run_hour(hour, expected):
    base_time = datetime.datetime(2026, 12, 6, hour, 30)
    floored = floor_to_run_hour(base_time, (0, 12))
    assert (floored.hour, floored.minute) == (expected, 0)


def test_previous_run():
    assert previous_run(datetime.datetime(2026, 12, 6, 0),
                        (0, 12)) == datetime.datetime(2026, 12, 5, 12)


def schema(base_time):
    return {
        'paths': {
            '/products/p/': {
                'get': {
                    'parameters': [{
                        'name': 'base_time',
                        'schema': {
                            'default': base_time
                        }
                    }]
                }
            }
        }
    }


def test_newest_run_is_cached(monkeypatch):
    calls = []

    def get(*args, **kwargs):
        calls.append(1)
        return FakeResponse(json_data=schema('2026-12-06T06:00:00Z'))

    monkeypatch.setattr('opencharts.requests.get', get)
    assert newest_run('p', (0, 12)) == datetime.datetime(2026, 12, 6, 0)
    assert newest_run('p', (0, 12)) == datetime.datetime(2026, 12, 6, 0)
    assert len(calls) == 1

    monkeypatch.setattr(opencharts, 'NEWEST_RUN_TTL', 0)
    newest_run('p', (0, 12))
    assert len(calls) == 2


def test_rate_limiter_spaces_requests(monkeypatch):
    sleeps = []
    monkeypatch.setattr('opencharts.time.sleep', sleeps.append)
    limiter = RateLimiter(min_interval=6)
    limiter.wait()
    limiter.wait()
    assert len(sleeps) == 1 and 5 < sleeps[0] <= 6


def test_rate_limiter_pause_and_resume():
    limiter = RateLimiter(cooldown=120)
    assert not limiter.paused
    limiter.pause()
    assert limiter.paused
    limiter.resume()
    assert not limiter.paused
