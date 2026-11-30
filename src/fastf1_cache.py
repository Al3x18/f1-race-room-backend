"""Coordinate FastF1's process-global download cache safely.

FastF1 cache configuration is global to the Python process, so concurrent
session/catalog loads could otherwise delete or disable each other's cache.
The context manager serializes that sensitive section and uses temporary data.
"""

from __future__ import annotations

import os
import shutil
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import fastf1 as ff1
from fastf1.exceptions import F1AuthError
from fastf1.internals.f1account import get_token


_RUNTIME_CACHE_DIR = Path("/tmp/fastf1-cache")
_FASTF1_CACHE_LOCK = threading.Lock()
_KNOWN_CACHE_DIRS = (
    _RUNTIME_CACHE_DIR,
    Path("/tmp/fastf1-cache"),
    Path("/tmp/.cache/fastf1"),
    Path.home() / ".fastf1",
    Path.home() / ".cache" / "fastf1",
    Path.cwd() / "custom_cache",
)


def disable_fastf1_cache() -> None:
    ff1.Cache.set_disabled()


def route_fastf1_cache_to_tmp() -> None:
    _RUNTIME_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ff1.Cache.configure(cache_dir=str(_RUNTIME_CACHE_DIR))
    ff1.Cache.set_enabled()


def ensure_fastf1_authentication() -> None:
    """Require non-interactive authentication before loading a session."""
    if not (os.getenv("F1_USERNAME") and os.getenv("F1_PASSWORD")):
        raise F1AuthError("Set F1_USERNAME and F1_PASSWORD in the server environment.")

    ff1.set_auth_method("password")
    # FastF1's transport can fall back to anonymous requests on login failure.
    # Resolve the token here so callers receive the sign-in failure directly.
    get_token()


def purge_fastf1_cache() -> None:
    for cache_dir in _KNOWN_CACHE_DIRS:
        shutil.rmtree(cache_dir, ignore_errors=True)


@contextmanager
def fastf1_cache_guard() -> Iterator[None]:
    # FastF1 cache configuration is process-global. Serializing this section
    # prevents concurrent telemetry/catalog loads from disabling or deleting
    # each other's temporary cache while still allowing PDF rendering to overlap.
    with _FASTF1_CACHE_LOCK:
        purge_fastf1_cache()
        try:
            route_fastf1_cache_to_tmp()
            yield
        finally:
            purge_fastf1_cache()
            disable_fastf1_cache()
