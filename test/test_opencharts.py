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
