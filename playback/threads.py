"""Carry Playback's context into the agent's own threads.

A new thread starts with an empty context, so a call made there would be neither recorded nor replayed: during a check
it would reach the real system. ``install`` wraps ``Thread.start`` and ``ThreadPoolExecutor.submit`` to hand over
Playback's own context only; the application's context variables behave exactly as before.
"""
from __future__ import annotations

import functools
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import tracing

_originals: dict[str, Callable] = {}
_lock = threading.Lock()


def _bound(context: Any, fn: Callable) -> Callable:
    """Run ``fn`` under ``context``, then restore whatever the thread had, so reused pool workers stay clean."""
    def run(*args: Any, **kwargs: Any) -> Any:
        token = tracing._CTX.set(context)
        try:
            return fn(*args, **kwargs)
        finally:
            tracing._CTX.reset(token)

    return run


def install() -> None:
    """Start handing Playback's context to new threads and pool tasks. Safe to call more than once."""
    with _lock:
        if _originals:
            return
        start, submit = threading.Thread.start, ThreadPoolExecutor.submit
        _originals.update(start=start, submit=submit)

        @functools.wraps(start)
        def start_in_context(thread: threading.Thread) -> None:
            context = tracing.current_context()
            if context != tracing._Ctx():
                thread.run = _bound(context, thread.run)  # type: ignore[method-assign]
            start(thread)

        @functools.wraps(submit)
        def submit_in_context(pool: ThreadPoolExecutor, fn: Callable, /, *args: Any, **kwargs: Any) -> Any:
            # Always bound, even when empty: a worker created during a run must not keep that run for later tasks.
            return submit(pool, _bound(tracing.current_context(), fn), *args, **kwargs)

        threading.Thread.start = start_in_context  # type: ignore[method-assign]
        ThreadPoolExecutor.submit = submit_in_context  # type: ignore[assignment]


def uninstall() -> None:
    """Put the standard library methods back."""
    with _lock:
        if not _originals:
            return
        threading.Thread.start = _originals["start"]  # type: ignore[method-assign]
        ThreadPoolExecutor.submit = _originals["submit"]  # type: ignore[method-assign]
        _originals.clear()
