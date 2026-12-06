"""Shared access to the ECMWF Opencharts API."""
import json
import os

import requests

from constants import OPENCHARTS_API_URL, OPENCHARTS_TIMEOUT
from logger_config import logger

PNG_MAGIC = b'\x89PNG\r\n\x1a\n'


class RateLimited(ValueError):
    """The API answered 429 Too many requests."""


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
