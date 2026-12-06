import os
import sys

import pytest

# Add the parent directory to the sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import opencharts


@pytest.fixture(autouse=True)
def clear_newest_run_cache():
    # the cache lives in the module, tests must not see each other's runs
    opencharts._newest_cache.clear()
    yield
    opencharts._newest_cache.clear()
