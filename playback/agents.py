"""Register an agent once so the dashboard and CLI can run it without a config file.

    import playback as pb

    @pb.agent
    def handle(message): ...

The registration is a small JSON file on this machine (``~/.playback/agents.json``, or ``$PLAYBACK_HOME``). It is written
only by processes running as you. The server deliberately never learns how to run an agent from incoming traces, because
anything that can post a trace could then make it execute code.
"""
from __future__ import annotations

import functools
import importlib
import importlib.util
import inspect
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable
from typing import Any

from . import tracing


LOADED_BY_PATH = "playback_registered_agent"


def registry_path() -> str:
    """Locate the agent registry file for this user.

    Returns:
        Path of ``agents.json`` inside ``$PLAYBACK_HOME`` or ``~/.playback``.
    """
    home = os.environ.get("PLAYBACK_HOME") or os.path.join(os.path.expanduser("~"), ".playback")
    return os.path.join(home, "agents.json")


def registered_agents() -> dict[str, dict]:
    """Read every agent registered on this machine.

    Returns:
        Registration mappings keyed by agent name; empty when nothing is registered or the file is unreadable.
    """
    try:
        with open(registry_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def register(fn: Callable) -> bool:
    """Write one ``@pb.agent`` function to the registry, so it can be run later.

    Args:
        fn: A function decorated with ``agent``.

    Returns:
        True when the registration was written. Failure is logged, never raised into the caller's code.
    """
    meta = getattr(fn, "__playback_agent__", None)
    if meta is None:
        return False
    raw = inspect.unwrap(fn)
    if "<locals>" in raw.__qualname__ or "." in raw.__qualname__:
        tracing._log(f"agent {meta['name']!r} not registered: it must be a top-level function")
        return False
    module = raw.__module__
    if module == LOADED_BY_PATH:   # loaded from its file by us: keep it loadable the same way
        module = None
    elif module == "__main__":
        spec = getattr(sys.modules.get("__main__"), "__spec__", None)
        module = spec.name if spec else None
    try:
        source = inspect.getfile(raw)
    except TypeError:   # compiled (Cython) functions: use the file of the module that defines them
        source = getattr(sys.modules.get(raw.__module__), "__file__", None)
    if not source:
        tracing._log(f"agent {meta['name']!r} not registered: cannot tell which file defines it")
        return False
    entry = {"name": meta["name"], "module": module, "function": raw.__name__,
             "file": os.path.abspath(source), "cwd": os.getcwd(), "python": sys.executable,
             "versions": meta["versions"], "guide": meta["guide"], "updatedAt": time.time() * 1000}
    try:
        _write({**registered_agents(), meta["name"]: entry})
    except OSError as e:
        tracing._log(f"agent {meta['name']!r} not registered: {e}")
        return False
    return True


def unregister(name: str) -> None:
    """Forget a registered agent, so it is no longer offered for checks.

    Args:
        name: Registered agent name; unknown names are ignored.

    Raises:
        OSError: If the registry file cannot be rewritten.
    """
    remaining = registered_agents()
    if remaining.pop(name, None) is not None:
        _write(remaining)


def _write(entries: dict[str, dict]) -> None:
    """Replace the registry file atomically, so a reader never sees half of it."""
    path = registry_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2)
    os.replace(tmp, path)


def load(entry: dict) -> Callable:
    """Import the registered function.

    Args:
        entry: One registration mapping from ``registered_agents``.

    Returns:
        The decorated function.

    Raises:
        ImportError: If the file or function no longer exists.
    """
    module, path = entry.get("module"), entry["file"]
    root = os.path.dirname(path)
    while os.path.isfile(os.path.join(root, "__init__.py")):
        root = os.path.dirname(root)
    for p in (entry.get("cwd"), os.path.dirname(path), root):
        if p and p not in sys.path:
            sys.path.insert(0, p)
    if module:
        mod = importlib.import_module(module)
    else:
        spec = importlib.util.spec_from_file_location(LOADED_BY_PATH, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
    fn = getattr(mod, entry["function"], None)
    if fn is None:
        raise ImportError(f"{entry['function']} is no longer defined in {path}")
    return fn


def agent(fn: Callable | None = None, *, name: str | None = None, versions: dict[str, dict[str, str]] | None = None,
          scorers: list | None = None, guide: dict | None = None, trace: bool = True) -> Callable:
    """Mark the function that takes one input and runs your agent.

    Calling it traces the run and registers the function, which enables "Check my change" in the dashboard.

    Args:
        fn: The function, when used as ``@pb.agent`` without arguments.
        name: Agent name; defaults to the function name.
        versions: Optional ``{label: {ENV_VAR: value}}`` choices offered when checking.
        scorers: Optional extra checks, run in addition to the built-in ones.
        guide: Optional step-by-step text the dashboard shows, used by example agents.
        trace: Set False when the function already opens its own root span.

    Returns:
        The wrapped function, or a decorator when called with arguments only.

    Example:
        ```python
        from playback import agent

        @agent
        def handle(message):
            return "done"
        ```
    """
    def deco(func: Callable) -> Callable:
        meta = {"name": name or func.__name__, "versions": versions or {}, "guide": guide, "scorers": scorers or []}
        seen = {"done": False}

        def remember() -> None:
            # A check must not rewrite the registration it was started from.
            if not seen["done"] and not os.environ.get("PLAYBACK_CHECK"):
                seen["done"] = True
                register(wrapper)

        def attributes(args: tuple) -> dict:
            value = args[0] if args else None
            text = value if isinstance(value, str) else json.dumps(value, default=str)
            return {**tracing.run_attributes(agent=meta["name"]), "playback.input": text}

        def finish(s: Any, out: Any) -> None:
            from .evals.scorers import text_of
            s.set_attribute("playback.output", text_of(out))

        if inspect.iscoroutinefunction(func):
            @functools.wraps(func)
            async def wrapper(*args, **kwargs):
                remember()
                if not trace:
                    return await func(*args, **kwargs)
                with tracing.span(meta["name"], attributes(args)) as s:
                    out = await func(*args, **kwargs)
                    finish(s, out)
                    return out
        else:
            @functools.wraps(func)
            def wrapper(*args, **kwargs):
                remember()
                if not trace:
                    return func(*args, **kwargs)
                with tracing.span(meta["name"], attributes(args)) as s:
                    out = func(*args, **kwargs)
                    finish(s, out)
                    return out
        wrapper.__playback_agent__ = meta
        return wrapper

    return deco(fn) if fn is not None else deco
