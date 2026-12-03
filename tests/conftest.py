"""Shared pytest fixtures."""

from __future__ import annotations

import gc
from typing import Iterator

import pytest


@pytest.fixture(autouse=True)
def _collect_tk_garbage_on_main_thread() -> Iterator[None]:
    """Collect leftover Tk objects on the main thread after every test.

    Otherwise a later garbage collection can run inside a background thread (e.g. the local upload
    server's request handler) and call into Tcl from there; while the main thread is blocked waiting
    on that same server, the two deadlock and the request times out.
    """
    yield
    gc.collect()
