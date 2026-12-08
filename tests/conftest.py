"""Shared test isolation.

``src.config`` reads most settings from the environment at import time, and
several tests reload it with a patched environment. Without a reset those
reloads leak module constants into later tests, so the suite passed only in file
order. Every test now starts and ends from a clean, hermetic state: no
``ANTIGRAVITY_BRIDGE_*`` variables (including ones exported by the developer's
shell), freshly imported config constants and empty module caches.
"""

import asyncio
import importlib
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_PREFIX = "ANTIGRAVITY_BRIDGE_"


def _reset_bridge_state() -> None:
    for key in [k for k in os.environ if k.startswith(_PREFIX)]:
        del os.environ[key]
    config = importlib.import_module("src.config")
    importlib.reload(config)

    cli = importlib.import_module("src.cli")
    tools = importlib.import_module("src.tools")
    cli.reset_health_cache()
    tools._models_cache = None
    tools._model_slugs_cache.clear()
    # Locks bind to the first event loop that contends them (Python 3.10), and
    # every async test runs in its own loop.
    cli._health_lock = asyncio.Lock()
    tools._models_lock = asyncio.Lock()


@pytest.fixture(autouse=True)
def _hermetic_bridge_state():
    _reset_bridge_state()
    yield
    _reset_bridge_state()
