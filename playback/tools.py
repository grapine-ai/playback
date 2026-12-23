"""Record and replay calls to non-HTTP tools.

HTTP capture (capture.py) records the requests a tool makes, but only through the HTTP clients it hooks. A tool that
reads a database, talks to an MCP server over stdio, reads files or uses any other client is invisible to it, so in a
test it would reach the real system. Recording at the tool level covers all of those:

    @pb.recorded_tool("get_customer")                       # decorator, sync or async
    def get_customer(customer_id: str) -> dict:
        return dict(db.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone())

    order = pb.run_tool("get_order", {"order_id": oid}, lambda: mcp_get_order(oid))            # inline, sync
    hits = await pb.arun_tool("search", {"q": q}, lambda: session.call_tool("search", {"q": q}))  # inline, async

Each call opens the same `tool <name>` span as pb.tool(...). While recording, the result (or the exception) is stored
on that span as `playback.tool_fixture`. While replaying (tracing.replaying / experiments), a recorded result is
returned, or the recorded exception re-raised, WITHOUT running the function. Matching: tool name + arguments
(canonical JSON, secret keys and `ignore_args` removed), served in recorded order like HTTP fixtures.

pb.tool(...) is unchanged: it traces a tool call but cannot replay it (a `with` block cannot skip its own body).
"""
from __future__ import annotations

import functools
import importlib
import inspect
import json
import re
from typing import Any
from collections.abc import Callable, Iterable

from . import tracing
from .fixtures import ReplayMiss, redact_arguments, served_markers
from .hashing import canonical

_DEFAULT_REPR = re.compile(r" at 0x[0-9a-fA-F]+>$")


class ReplayedToolError(Exception):
    """Raised in replay for a recorded tool error whose original exception class could not be rebuilt.
    The message is "<original type>: <original message>".

    Example:
    ```python
    from playback import ReplayedToolError
    try:
        raise ReplayedToolError("TimeoutError: backend unavailable")
    except ReplayedToolError as exc:
        print(exc)
    ```

    """


def _stable(o: Any) -> str:
    """JSON fallback for non-JSON arguments. Default reprs ("<Conn object at 0x...>") change every run, which would make
    every replay miss, so they collapse to the type name.
    """
    r = repr(o)
    return f"<{type(o).__name__}>" if _DEFAULT_REPR.search(r) else str(o)


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=_stable))


def bind_arguments(fn: Callable, args: tuple, kwargs: dict) -> dict:
    """Normalize a function call into a JSON-ready argument mapping.

    Args:
        fn: Callable whose signature determines how positional and keyword values are combined.
        args: Positional values passed to the callable.
        kwargs: Keyword values passed to the callable.
    Returns:
        Bound parameter names and JSON-safe values, or raw args/kwargs when the signature cannot be inspected.

    Args:
    """
    try:
        sig = inspect.signature(fn)
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
    except (TypeError, ValueError):
        return _jsonable({"args": list(args), "kwargs": kwargs})
    params = list(sig.parameters)
    out: dict[str, Any] = {}
    for pname, value in bound.arguments.items():
        if params and pname == params[0] and pname in ("self", "cls"):
            continue
        kind = sig.parameters[pname].kind
        if kind is inspect.Parameter.VAR_POSITIONAL:
            out[pname] = list(value)
        elif kind is inspect.Parameter.VAR_KEYWORD:
            out.update(value)
        else:
            out[pname] = value
    return _jsonable(out)


def _error_record(e: BaseException) -> dict:
    t = type(e)
    try:
        args = json.loads(json.dumps(list(e.args)))
    except (TypeError, ValueError):
        args = [str(e)]
    return {"type": t.__qualname__, "module": t.__module__, "message": str(e), "args": args}


def rebuild_error(err: dict) -> BaseException:
    """The recorded exception, as its original class when that can be imported, else ReplayedToolError.

    Args:
        err: Serialized exception record containing module, qualified type, message, and constructor arguments.
    Returns:
        Reconstructed original exception when importable, otherwise a ReplayedToolError.

    Args:
    """
    try:
        obj: Any = importlib.import_module(err["module"])
        for part in err["type"].split("."):
            obj = getattr(obj, part)
        if isinstance(obj, type) and issubclass(obj, BaseException):
            args = err.get("args") or [err.get("message", "")]
            try:
                return obj(*args)
            except Exception:
                exc = obj.__new__(obj)
                exc.args = tuple(args)
                return exc
    except Exception:
        pass
    return ReplayedToolError(f"{err.get('type')}: {err.get('message')}")


def _limits() -> tuple[bool, int]:
    cfg = tracing.config()
    return (cfg is None or cfg.record_fixtures), (cfg.max_fixture_bytes if cfg else 262_144)


def _record(span: tracing.Span, name: str, arguments: Any, t0: float, *, result: Any = None, error: dict | None = None,
            encode: Callable[[Any], Any] | None = None) -> None:
    enabled, max_bytes = _limits()
    if not enabled:
        return
    fixture: dict[str, Any] = {"tool": name, "arguments": arguments, "durationMs": tracing.now_ms() - t0}
    if error is not None:
        fixture["error"] = error
    else:
        try:
            fixture["result"] = json.loads(json.dumps(encode(result) if encode else result))
        except (TypeError, ValueError) as e:
            span.set_attribute("playback.tool_fixture.skipped", "not_json")
            tracing._log(f'tool "{name}": result is not JSON ({e}); not recorded, so replay will run the tool. '
                         f"Pass encode= / decode= to pb.recorded_tool / run_tool.")
            return
    raw = json.dumps(fixture)
    if len(raw) > max_bytes:
        span.set_attribute("playback.tool_fixture.skipped", "too_large")
        return
    span.set_attribute("playback.tool_fixture", raw)


_LIVE = object()


def _from_replay(t: tracing.ToolCall, name: str, arguments: Any, ignore_args: Iterable[str],
                 decode: Callable[[Any], Any] | None) -> Any:
    """Answer from the active replay: a value, a raised recorded error, a raised ReplayMiss, or _LIVE (run the tool).
    """
    replay = tracing.current_context().replay
    if replay is None:
        return _LIVE
    if not replay.serves_tool(name):
        if replay.tools != "off":  # replaying with tool recordings on, but this tool has none: its function runs
            t.span.set_attribute("playback.replay.ran_live", True)
        return _LIVE
    hit = replay.next_tool(name, arguments, ignore_args)
    s = t.span
    if hit is not None:
        s.set_attribute("playback.tool_fixture", json.dumps(served_markers(s, hit)))
        if "error" in hit:
            raise rebuild_error(hit["error"])
        value = t.result(hit.get("result"))
        return decode(value) if decode else value
    # Keep the attempted call on the span so scorers can still see what the agent tried to do.
    s.set_attribute("playback.tool_replay_miss", json.dumps({"tool": name, "arguments": arguments}))
    if replay.on_miss != "passthrough":
        raise ReplayMiss(f"playback replay: no recorded result for tool {name}({canonical(arguments)[:200]})")
    s.set_attribute("playback.replay.passthrough", True)
    return _LIVE


def run_tool(name: str, arguments: Any, fn: Callable[[], Any], *, ignore_args: Iterable[str] = (),
             encode: Callable[[Any], Any] | None = None, decode: Callable[[Any], Any] | None = None) -> Any:
    """Run a synchronous tool once, recording its result or replaying a prior result.

    arguments    what identifies this call (any JSON-able value); used for matching and shown in the trace
    ignore_args  argument keys left out of matching (timestamps, request ids)
    encode       result -> JSON-able value, for results that are not plain JSON (e.g. lambda o: o.model_dump())
    decode       recorded JSON value -> the type your code expects (e.g. Order.model_validate)

    Args:
        name: Stable tool name used to match the recorded result during replay.
        arguments: JSON-compatible inputs used for fixture matching and trace display.
        fn: Zero-argument callback that performs the live operation when recording or passing through.
        ignore_args: Argument keys excluded from fixture matching, such as request IDs.
        encode: Convert a custom result object to JSON-compatible data before recording.
        decode: Rebuild the caller's result type from recorded JSON during replay.
    Returns:
        The live or recorded tool result, optionally passed through decode during replay.
    Raises:
        TypeError: Raised when the operation cannot proceed.
    Example:
    ```python
    from playback import run_tool
    order = run_tool("get_order", {"order_id": "o-17"}, lambda: lookup_order("o-17"))
    ```

    Args:
    Raises:
        TypeError: Raised when the operation cannot proceed.

    """
    arguments = redact_arguments(_jsonable(arguments))
    with tracing.tool(name, arguments) as t:
        got = _from_replay(t, name, arguments, ignore_args, decode)
        if got is not _LIVE:
            return got
        t0 = tracing.now_ms()
        try:
            value = fn()
        except Exception as e:
            _record(t.span, name, arguments, t0, error=_error_record(e))
            raise
        if inspect.isawaitable(value):
            if inspect.iscoroutine(value):
                value.close()
            raise TypeError(f'tool "{name}" returned an awaitable: use `await pb.arun_tool(...)`')
        _record(t.span, name, arguments, t0, result=value, encode=encode)
        t.result(value)
        return value


async def arun_tool(name: str, arguments: Any, fn: Callable[[], Any], *, ignore_args: Iterable[str] = (),
                    encode: Callable[[Any], Any] | None = None, decode: Callable[[Any], Any] | None = None) -> Any:
    """Record or replay a tool whose live callback may return an awaitable.

    Args:
        name: Stable tool name used to match the recorded result during replay.
        arguments: JSON-compatible inputs used for fixture matching and trace display.
        fn: Zero-argument callback that performs the live operation when recording or passing through.
        ignore_args: Argument keys excluded from fixture matching, such as request IDs.
        encode: Convert a custom result object to JSON-compatible data before recording.
        decode: Rebuild the caller's result type from recorded JSON during replay.
    Returns:
        The live or recorded result, awaiting the callback when it returns an awaitable.
    Example:
    ```python
    from playback import arun_tool
    result = await arun_tool("search", {"query": "refund"}, lambda: client.search("refund"))
    ```

    Args:

    """
    arguments = redact_arguments(_jsonable(arguments))
    with tracing.tool(name, arguments) as t:
        got = _from_replay(t, name, arguments, ignore_args, decode)
        if got is not _LIVE:
            return got
        t0 = tracing.now_ms()
        try:
            value = fn()
            if inspect.isawaitable(value):
                value = await value
        except Exception as e:
            _record(t.span, name, arguments, t0, error=_error_record(e))
            raise
        _record(t.span, name, arguments, t0, result=value, encode=encode)
        t.result(value)
        return value


def recorded_tool(name: str | Callable | None = None, *, ignore_args: Iterable[str] = (),
                  encode: Callable[[Any], Any] | None = None, decode: Callable[[Any], Any] | None = None) -> Callable:
    """Decorate a sync or async function so calls are recorded and replayable.

    @pb.recorded_tool("get_customer", ignore_args=["request_id"])
    def get_customer(customer_id, request_id=None): ...

    Also usable bare: `@pb.recorded_tool` (the tool is named after the function).

    Args:
        name: Optional stable fixture name; when omitted, the function name is used.
        ignore_args: Argument keys excluded from matching.
        encode: Convert non-JSON results to JSON-compatible values before recording.
        decode: Rebuild recorded JSON results into the function's expected type.
    Returns:
        A decorator that wraps the target function with recording and replay behavior.
    Example:
    ```python
    from playback import recorded_tool
    @recorded_tool("get_customer", ignore_args=("request_id",))
    def get_customer(customer_id, request_id=None):
        return database.fetch(customer_id)
    ```

    Args:

    """
    def deco(fn: Callable) -> Callable:
        tool_name = name if isinstance(name, str) else fn.__name__
        opts = {"ignore_args": tuple(ignore_args), "encode": encode, "decode": decode}
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def aw(*a, **kw):
                return await arun_tool(tool_name, bind_arguments(fn, a, kw), lambda: fn(*a, **kw), **opts)
            return aw

        @functools.wraps(fn)
        def w(*a, **kw):
            return run_tool(tool_name, bind_arguments(fn, a, kw), lambda: fn(*a, **kw), **opts)
        return w

    if callable(name):
        return deco(name)
    return deco


__all__ = ["recorded_tool", "run_tool", "arun_tool", "ReplayedToolError", "bind_arguments", "rebuild_error"]
