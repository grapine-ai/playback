"""Trace agent work with spans, capture helpers, and an OTLP exporter.

    init()            start exporting spans (OTLP/JSON) to the playback server and install HTTP capture
    span()            context manager: a span that is "active" for the code inside it (contextvars)
    llm() / tool()    spans carrying OpenTelemetry gen_ai.* attributes for model and tool calls
    traced            decorator form of span() for sync and async functions
    capture_run()     run a function as a ROOT trace and also get its spans back locally (used by evals)
    replaying()       inside it, captured HTTP calls are answered from recorded fixtures (see capture.py)

The active span lives in a ContextVar, so it follows your code through function calls and `await`s, and each asyncio
task or eval worker thread has its own. Nothing here ever raises into your code because of tracing itself: if init()
was not called, spans are still created (so evals can collect them locally) but nothing is exported.
"""
from __future__ import annotations

import asyncio
import atexit
import contextvars
import functools
import http.client
import inspect
import json
import os
import re
import secrets
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any
from collections.abc import Callable, Iterator
from urllib.parse import urlsplit

from .otlp import encode_spans

# ---------------------------------------------------------------------------------------------------- clock

_T0_NS = time.time_ns()
_P0_NS = time.perf_counter_ns()


def now_ms() -> float:
    """Wall-clock milliseconds with perf_counter precision (time.time() is coarse on some platforms).

    Returns:
        The updated span, returned value, or resolved context described by this API.

    """
    return (_T0_NS + (time.perf_counter_ns() - _P0_NS)) / 1e6


def _log(*args: Any) -> None:
    if os.environ.get("PLAYBACK_LOG_LEVEL"):
        print("[playback]", *args, file=sys.stderr)


# ---------------------------------------------------------------------------------------------------- context

@dataclass(frozen=True)
class _Ctx:
    span: "Span | None" = None
    collector: "list[Span] | None" = None
    replay: Any = None  # fixtures.Replay


_CTX: contextvars.ContextVar[_Ctx] = contextvars.ContextVar("playback_ctx", default=_Ctx())


def current_context() -> _Ctx:
    """Return the context-local state used by tracing and replay.

    Returns:
        The updated span, returned value, or resolved context described by this API.

    """
    return _CTX.get()


def active_span() -> "Span | None":
    """Return the span active in the current task, if one exists.

    Returns:
        The updated span, returned value, or resolved context described by this API.
    Example:
    ```python
    from playback import active_span
    assert active_span() is not None
    ```

    """
    return _CTX.get().span


def current_trace_id() -> str | None:
    """Return the trace ID of the active span, if one exists.

    Returns:
        The updated span, returned value, or resolved context described by this API.
    Example:
    ```python
    from playback import current_trace_id
    assert current_trace_id() is not None
    ```

    """
    s = active_span()
    return s.trace_id if s else None


# ---------------------------------------------------------------------------------------------------- spans

class Span:
    """Represent one timed unit of work and collect its trace attributes and events.

    Args:
        name: Human-readable operation name shown in the trace.
        kind: Span kind, such as internal, client, or server.
        attributes: Initial trace attributes to attach to this span.
        parent: Parent span whose trace identity this span inherits.
        trace_id: Explicit trace ID for a root span.
        collector: Optional list receiving the completed span.

    Example:
    ```python
    from playback import Span
    with Span("load customer", attributes={"customer.id": "c-42"}) as span:
        span.set_attribute("cache.hit", True)
    ```

    """
    def __init__(self, name: str, *, kind: str = "internal", attributes: dict | None = None,
                 parent: "Span | None" = None, trace_id: str | None = None, collector: list | None = None):
        self.trace_id = parent.trace_id if parent else (trace_id or secrets.token_hex(16))
        self.span_id = secrets.token_hex(8)
        self.parent_span_id = parent.span_id if parent else None
        self.name = name
        self.kind = kind
        self.attributes: dict[str, Any] = {}
        self.events: list[dict] = []
        self.status_code = "unset"
        self.status_message = ""
        self.start_ms = now_ms()
        self.end_ms: float | None = None
        self._collector = collector
        self.set_attributes(attributes or {})

    def set_attribute(self, key: str, value: Any) -> "Span":
        """Attach one non-None value to this span.

        Args:
            key: Attribute name to set on the span.
            value: Value to record or return.
        Returns:
            The updated span, returned value, or resolved context described by this API.

        Args:
            key: Attribute name to set on the span.
            value: Value to record or return.

        """
        if value is not None:
            self.attributes[key] = value
        return self

    def set_attributes(self, attrs: dict) -> "Span":
        """Attach each non-None mapping value to this span.

        Args:
            attrs: Mapping of attribute names to values.
        Returns:
            The updated span, returned value, or resolved context described by this API.

        Args:
            attrs: Mapping of attribute names to values.

        """
        for k, v in attrs.items():
            self.set_attribute(k, v)
        return self

    def add_event(self, name: str, attributes: dict | None = None) -> "Span":
        """Append a timestamped event to this span.

        Args:
            attributes: Initial attributes to attach to the span.
            name: Operation name shown in the trace.
        Returns:
            The updated span, returned value, or resolved context described by this API.

        Args:
            attributes: Initial attributes to attach to the span.
            name: Operation name shown in the trace.

        """
        self.events.append({"name": name, "timeMs": now_ms(), "attributes": attributes or {}})
        return self

    def record_exception(self, exc: BaseException) -> "Span":
        """Record the exception type, message, and formatted traceback as an event.

        Args:
            exc: Exception whose details should be recorded.
        Returns:
            The updated span, returned value, or resolved context described by this API.

        Args:
            exc: Exception whose details should be recorded.

        """
        return self.add_event("exception", {
            "exception.type": type(exc).__name__,
            "exception.message": str(exc),
            "exception.stacktrace": "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-8000:],
        })

    def set_status(self, code: str, message: str = "") -> "Span":
        """Set the outcome code and optional description for this span.

        Args:
            code: Span outcome code.
            message: Optional outcome description.
        Returns:
            The updated span, returned value, or resolved context described by this API.

        Args:
            code: Span outcome code.
            message: Optional outcome description.

        """
        self.status_code, self.status_message = code, message
        return self

    @property
    def traceparent(self) -> str:
        """Format this span identity as a W3C traceparent header.

        Returns:
            The updated span, returned value, or resolved context described by this API.

        """
        return f"00-{self.trace_id}-{self.span_id}-01"

    def end(self) -> None:
        """Finish this span once and send it to its collector or exporter.


        """
        if self.end_ms is not None:
            return
        self.end_ms = now_ms()
        if self._collector is not None:
            self._collector.append(self)
        if _exporter is not None:
            _exporter.add(self)

    def to_dict(self) -> dict:
        """Return this span in the JSON-compatible shape used by the exporter.

        Returns:
            The updated span, returned value, or resolved context described by this API.

        """
        return {
            "traceId": self.trace_id, "spanId": self.span_id, "parentSpanId": self.parent_span_id,
            "name": self.name, "kind": self.kind, "startMs": self.start_ms,
            "endMs": self.end_ms if self.end_ms is not None else now_ms(),
            "attributes": dict(self.attributes), "events": list(self.events),
            "status": {"code": self.status_code, "message": self.status_message},
        }


@contextmanager
def span(name: str, attributes: dict | None = None, *, kind: str = "internal", root: bool = False,
         trace_id: str | None = None) -> Iterator[Span]:
    """A span that is active for the body of the `with` block. Child of the active span unless root=True.

    Exceptions are recorded on the span (status=error) and re-raised. The span always ends.

    Args:
        attributes: Initial attributes to attach to the span.
        kind: Span kind, such as internal or client.
        name: Operation name shown in the trace.
        root: Start a new trace instead of inheriting the active span.
        trace_id: Explicit trace ID for a root span.
    Yields:
        The span, call record, or replay value yielded by this context manager.
    Example:
    ```python
    from playback import span
    with span("index documents") as current:
        current.set_attribute("documents.count", 3)
    ```

    Args:
        attributes: Initial attributes to attach to the span.
        kind: Span kind, such as internal or client.
        name: Operation name shown in the trace.
        root: Start a new trace instead of inheriting the active span.
        trace_id: Explicit trace ID for a root span.

    """
    ctx = _CTX.get()
    s = Span(name, kind=kind, attributes=attributes, parent=None if root else ctx.span,
             trace_id=trace_id, collector=ctx.collector)
    token = _CTX.set(replace(ctx, span=s))
    try:
        yield s
        if s.status_code == "unset":
            s.set_status("ok")
    except BaseException as e:
        if not isinstance(e, GeneratorExit):
            s.record_exception(e)
            s.set_status("error", str(e) or type(e).__name__)
        raise
    finally:
        _CTX.reset(token)
        s.end()


def traced(name: str | None = None, **attributes: Any) -> Callable:
    """Decorator: run the function inside span(name). Works for sync and async functions.

    Args:
        name: Operation name shown in the trace.
        **attributes: Default trace attributes attached to each decorated call.
    Returns:
        The updated span, returned value, or resolved context described by this API.
    Example:
    ```python
    from playback import traced
    @traced("refresh", component="cache")
    def refresh_cache():
        return cache.refresh()
    ```

    Args:
        **meta: Defaults such as environment, version, release, or session metadata.

    Args:
        name: Operation name shown in the trace.

    """
    def deco(fn: Callable) -> Callable:
        span_name = name or fn.__qualname__
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def aw(*a, **kw):
                with span(span_name, attributes):
                    return await fn(*a, **kw)
            return aw

        @functools.wraps(fn)
        def w(*a, **kw):
            with span(span_name, attributes):
                return fn(*a, **kw)
        return w
    return deco


def _json(value: Any, limit: int = 50_000) -> str | None:
    try:
        s = json.dumps(value, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        return None
    return s[:limit] + "...[truncated]" if len(s) > limit else s


# ---------------------------------------------------------------------------------------------------- semantic helpers

ATTR_KEYS = {
    "session": "session.id", "conversation": "gen_ai.conversation.id", "user": "user.id",
    "agent": "gen_ai.agent.name", "environment": "deployment.environment.name", "version": "service.version",
    "release": "langfuse.release", "tags": "langfuse.tags", "metadata": "gen_ai.metadata",
    "input": "playback.input", "output": "playback.output",
}
"""Canonical attribute names used by the public metadata helpers.

Example:
    ```python
    from playback import ATTR_KEYS

    print(ATTR_KEYS["session"])
    ```
"""
_defaults: dict[str, Any] = {}


def set_default_run_attributes(**meta: Any) -> None:
    """Identity/metadata applied by run_attributes() when not given explicitly (e.g. environment, version).

    Args:
        **meta: Default trace metadata, such as environment, release, or version.

    Example:
    ```python
    from playback import set_default_run_attributes
    set_default_run_attributes(environment="staging", version="2.4.0")
    ```

    """
    _defaults.clear()
    _defaults.update(meta)


def run_attributes(*, session: str | None = None, user: str | None = None, agent: str | None = None,
                   version: str | None = None, environment: str | None = None, release: str | None = None,
                   conversation: str | None = None, tags: list[str] | str | None = None,
                   metadata: dict | None = None) -> dict:
    """Convert identity and deployment metadata to canonical trace attributes.

    Args:
        session: Session identifier to associate with the trace.
        user: User identifier to associate with the trace.
        agent: Agent name recorded on the trace.
        version: Application version recorded on the trace.
        environment: Deployment environment name.
        release: Release label for the running application.
        conversation: Conversation identifier to associate with the trace.
        tags: One or more tags to attach to the trace.
        metadata: Additional metadata serialized onto the trace.

    Returns:
        A mapping of canonical attribute names to values.

    Example:
        ```python
        from playback import run_attributes

        attrs = run_attributes(session="session-7", environment="staging")
        print(attrs["session.id"])
        ```
    """

    m = {**_defaults, **{k: v for k, v in dict(session=session, user=user, agent=agent, version=version,
                                                environment=environment, release=release, conversation=conversation,
                                                tags=tags, metadata=metadata).items() if v is not None}}
    out: dict[str, Any] = {}
    for k in ("session", "conversation", "user", "agent", "environment", "version", "release"):
        if m.get(k):
            out[ATTR_KEYS[k]] = str(m[k])
    if m.get("tags"):
        tags = m["tags"] if isinstance(m["tags"], list) else [m["tags"]]
        out[ATTR_KEYS["tags"]] = [str(t) for t in tags if t]
    if m.get("metadata"):
        out[ATTR_KEYS["metadata"]] = json.dumps(m["metadata"], default=str)
    return out


class LLMCall:
    """Yielded by llm(). Call .record(...) with what the model returned.

    Example:
    ```python
    from playback import LLMCall
    with llm("model-name") as call:
        response = client.complete(...)
        call.record(response.text, input_tokens=12, output_tokens=8)
    ```

    Args:
        s: Span that records the model call.
        record_outputs: Whether returned model text is recorded on the span.
    """

    def __init__(self, s: Span, record_outputs: bool):
        self.span = s
        self._record_outputs = record_outputs

    def record(self, text: str | None = None, *, input_tokens: int | None = None, output_tokens: int | None = None,
               model: str | None = None, cost_usd: float | None = None) -> None:
        """Attach model output and usage details to the span when configured.

        Args:
            cost_usd: Model call cost in US dollars.
            input_tokens: Number of input tokens reported by the provider.
            model: Model name reported by the provider.
            output_tokens: Number of output tokens reported by the provider.
            text: Text returned by the model.

        Args:
            cost_usd: Model call cost in US dollars.
            input_tokens: Number of input tokens reported by the provider.
            model: Model name reported by the provider.
            output_tokens: Number of output tokens reported by the provider.
            text: Text returned by the model.

        """
        if model:
            self.span.set_attribute("gen_ai.response.model", model)
        self.span.set_attribute("gen_ai.usage.input_tokens", input_tokens)
        self.span.set_attribute("gen_ai.usage.output_tokens", output_tokens)
        if cost_usd is not None:
            self.span.set_attribute("playback.cost_usd", float(cost_usd))
        if self._record_outputs and text is not None:
            self.span.set_attribute("gen_ai.output.messages", _json([{"role": "assistant", "content": text}]))


@contextmanager
def llm(*, provider: str = "unknown", model: str = "unknown", messages: list | None = None, system: str | None = None,
        temperature: float | None = None, max_tokens: int | None = None, agent: str | None = None,
        record_inputs: bool = True, record_outputs: bool = True) -> Iterator[LLMCall]:
    """Record model request metadata and yield a handle for recording its response.

    with llm(provider="anthropic", model="claude-opus-5-5", system=SYSTEM, messages=msgs) as call:
    resp = client.messages.create(...)
    call.record(text, input_tokens=resp.usage.input_tokens, output_tokens=resp.usage.output_tokens)

    Args:
        agent: Agent name recorded with the model request.
        max_tokens: Maximum response token count sent with the request.
        messages: Chat messages sent to the model.
        model: Model name reported by the provider.
        provider: Provider name recorded on the span.
        record_inputs: Whether to include messages in the span.
        record_outputs: Whether to record returned model text.
        system: Optional system message sent to the model.
        temperature: Sampling temperature sent with the request.
    Yields:
        The span, call record, or replay value yielded by this context manager.
    Example:
    ```python
    from playback import llm
    with llm(provider="example", model="demo-model") as call:
        call.record("answer", input_tokens=4, output_tokens=2)
    ```

    Args:
        agent: Agent name recorded with the model request.
        max_tokens: Maximum response token count sent with the request.
        messages: Chat messages sent to the model.
        model: Model name reported by the provider.
        provider: Provider name recorded on the span.
        record_inputs: Whether to include messages in the span.
        record_outputs: Whether to record returned model text.
        system: Optional system message sent to the model.
        temperature: Sampling temperature sent with the request.

    """
    attrs: dict[str, Any] = {
        "gen_ai.operation.name": "chat", "gen_ai.provider.name": provider, "gen_ai.request.model": model,
        "gen_ai.request.temperature": temperature, "gen_ai.request.max_tokens": max_tokens, "gen_ai.agent.name": agent,
    }
    if record_inputs:
        attrs["gen_ai.input.messages"] = _json(([{"role": "system", "content": system}] if system else []) + list(messages or []))
    with span(f"chat {model}", attrs, kind="client") as s:
        yield LLMCall(s, record_outputs)


class ToolCall:
    """Yielded by tool(). Call .result(value) with what the tool returned.

    Example:
    ```python
    from playback import ToolCall
    with tool("lookup", {"key": "customer-42"}) as call:
        result = lookup("customer-42")
        call.result(result)
    ```

    Args:
        s: Span that records the tool invocation.
    """

    def __init__(self, s: Span):
        self.span = s

    def result(self, value: Any) -> Any:
        """Record a tool result on the span and return the original value.

        Args:
            value: Value to record or return.
        Returns:
            The updated span, returned value, or resolved context described by this API.

        Args:
            value: Value to record or return.

        """
        self.span.set_attribute("gen_ai.tool.call.result", _json(value, 20_000))
        return value


@contextmanager
def tool(name: str, arguments: Any = None) -> Iterator[ToolCall]:
    """A tool call (arguments and result recorded). HTTP calls made inside become its children.

    Args:
        arguments: Tool arguments recorded on the span.
        name: Operation name shown in the trace.
    Yields:
        The span, call record, or replay value yielded by this context manager.
    Example:
    ```python
    from playback import tool
    with tool("lookup", {"customer_id": "c-42"}) as call:
        call.result({"name": "Ada"})
    ```

    Args:
        arguments: Tool arguments recorded on the span.
        name: Operation name shown in the trace.

    """
    with span(f"tool {name}", {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name,
                               "gen_ai.tool.call.arguments": _json(arguments)}) as s:
        yield ToolCall(s)


# ---------------------------------------------------------------------------------------------------- export

@dataclass
class Config:
    """Store the resolved endpoint and export options used by the SDK.


    """
    base_url: str
    url: str
    api_key: str
    service_name: str
    headers: dict = field(default_factory=dict)
    flush_interval: float = 1.0
    record_fixtures: bool = True
    max_fixture_bytes: int = 262_144


_config: Config | None = None
_exporter: "_Exporter | None" = None


def config() -> Config | None:
    """Return the active exporter configuration, or None before initialization.

    Returns:
        The updated span, returned value, or resolved context described by this API.

    """
    return _config


_EXPORT_RETRY_SECONDS = 300.0   # total retry budget per batch, then the batch is dropped
_EXPORT_RETRY_MAX_DELAY = 30.0  # longest single wait between attempts (a longer Retry-After is capped to this)
_RETRY_STATUSES = {429, 500, 502, 503, 504}
_QUEUE_MAX_SPANS = 2048         # in-memory queue bound (OTEL's default): oldest spans dropped past this


def _retry_after_seconds(value: str | None) -> float | None:
    """Parse a Retry-After header as delay-seconds; the HTTP-date form falls back to plain backoff."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


class _Exporter:
    """Batches finished spans and POSTs them as OTLP/JSON. Every `flush_interval` seconds or at 100 spans.

    A batch that fails with 429/5xx or a connection error is retried with backoff (honoring Retry-After)
    for up to `_EXPORT_RETRY_SECONDS`, then dropped; other 4xx responses are dropped at once. Retries run
    on the exporter thread with the send lock held, so `flush()` waits for them, but agent code never does.
    The queue holds at most `_QUEUE_MAX_SPANS` spans; past that the oldest queued spans are dropped, so a
    long outage cannot grow agent memory without bound.

    Uses http.client directly (never urllib/requests/httpx), so exports are never captured or replayed.
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.queue: list[Span] = []
        self.dropped = 0
        self._dropped_logged = 0
        self.lock = threading.Lock()
        self.send_lock = threading.Lock()
        self.wake = threading.Event()
        self.stopping = False
        self._stop_event = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="playback-exporter", daemon=True)
        self.thread.start()

    def add(self, s: Span) -> None:
        with self.lock:
            self.queue.append(s)
            overflow = len(self.queue) - _QUEUE_MAX_SPANS
            if overflow > 0:
                # Bound memory during a long outage: drop the oldest queued spans (the newest data is
                # the most useful), and log the running total at most every 512 drops.
                del self.queue[:overflow]
                self.dropped += overflow
                if self.dropped - self._dropped_logged >= 512:
                    self._dropped_logged = self.dropped
                    _log("exporter queue full; dropped spans so far", self.dropped)
            if len(self.queue) >= 100:
                self.wake.set()

    def _loop(self) -> None:
        while not self.stopping:
            self.wake.wait(self.cfg.flush_interval)
            self.wake.clear()
            self.drain()

    def drain(self) -> None:
        with self.send_lock:  # also makes flush() wait for an in-flight batch
            with self.lock:
                batch, self.queue = self.queue, []
            if batch:
                self._send(batch)

    def _send(self, batch: list[Span]) -> None:
        try:
            body = json.dumps(encode_spans([s.to_dict() for s in batch], self.cfg.service_name), default=str).encode()
        except Exception as e:  # tracing must never break the agent
            _log("export error", e)
            return
        deadline = time.monotonic() + _EXPORT_RETRY_SECONDS
        delay = 1.0
        while True:
            status, retry_after, data, error = self._post(body)
            if error is None and status is not None and status < 300:
                return
            retryable = error is not None or status in _RETRY_STATUSES
            if not retryable or self.stopping:
                if error is not None:
                    _log("export error", error)
                else:
                    _log("export failed", status, data[:300])
                return
            wait = delay if retry_after is None else min(max(retry_after, delay), _EXPORT_RETRY_MAX_DELAY)
            if time.monotonic() + wait > deadline:
                _log("export gave up after retries", status if error is None else error)
                return
            if self._stop_event.wait(wait):
                return   # shutdown: drop the batch rather than hold the process open
            delay = min(delay * 2, _EXPORT_RETRY_MAX_DELAY)

    def _post(self, body: bytes) -> tuple[int | None, float | None, bytes, Exception | None]:
        """Make one export attempt. Returns (status, Retry-After seconds, response body, exception)."""
        u = urlsplit(self.cfg.url)
        conn_cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(u.hostname, u.port, timeout=15)
        try:
            conn.request("POST", u.path or "/v1/traces", body, {
                "content-type": "application/json", "x-playback-key": self.cfg.api_key, **self.cfg.headers})
            res = conn.getresponse()
            return res.status, _retry_after_seconds(res.getheader("Retry-After")), res.read(), None
        except Exception as e:  # tracing must never break the agent
            return None, None, b"", e
        finally:
            conn.close()

    def stop(self) -> None:
        self.stopping = True
        self._stop_event.set()
        self.wake.set()
        self.thread.join(timeout=5)
        self.drain()


def init(endpoint: str | None = None, *, api_key: str | None = None, service_name: str | None = None,
         headers: dict | None = None, flush_interval: float = 1.0, capture_http: bool = True,
         record_fixtures: bool = True, max_fixture_bytes: int = 262_144, skip_hosts: list[str] | None = None) -> None:
    """Configure span export and optionally install HTTP capture.

    Env fallbacks: PLAYBACK_INGEST_URL (default http://localhost:4318), PLAYBACK_API_KEY, PLAYBACK_SERVICE_NAME /
    OTEL_SERVICE_NAME. Calling init() twice is a no-op; call shutdown() first to re-configure.

    Args:
        api_key: Credential sent to the Playback ingest endpoint.
        capture_http: Install HTTP interception when true.
        endpoint: Playback ingest URL, optionally including `/v1/traces`.
        flush_interval: Maximum seconds to wait before exporting a batch.
        headers: Additional HTTP headers sent with each export.
        max_fixture_bytes: Maximum response body size saved as a fixture.
        record_fixtures: Enable recording HTTP responses as fixtures.
        service_name: Service name attached to exported spans.
        skip_hosts: Hosts excluded from HTTP capture.
    Example:
    ```python
    from playback import init
    init(endpoint="http://localhost:4318", service_name="worker")
    try:
        with span("process job"):
            pass
    finally:
        shutdown()
    ```

    Args:
        api_key: Credential sent to the Playback ingest endpoint.
        capture_http: Install HTTP interception when true.
        endpoint: Playback ingest URL, optionally including `/v1/traces`.
        flush_interval: Maximum seconds to wait before exporting a batch.
        headers: Additional HTTP headers sent with each export.
        max_fixture_bytes: Maximum response body size saved as a fixture.
        record_fixtures: Enable recording HTTP responses as fixtures.
        service_name: Service name attached to exported spans.
        skip_hosts: Hosts excluded from HTTP capture.

    """
    global _config, _exporter
    if _config is not None:
        return
    raw = endpoint or os.environ.get("PLAYBACK_INGEST_URL") or "http://localhost:4318"
    base = re.sub(r"/v1/traces/?$", "", raw).rstrip("/")
    _config = Config(
        base_url=base, url=f"{base}/v1/traces",
        api_key=api_key or os.environ.get("PLAYBACK_API_KEY") or "pb_dev",
        service_name=service_name or os.environ.get("PLAYBACK_SERVICE_NAME") or os.environ.get("OTEL_SERVICE_NAME") or "agent",
        headers=headers or {}, flush_interval=flush_interval, record_fixtures=record_fixtures,
        max_fixture_bytes=max_fixture_bytes,
    )
    if skip_hosts is not None:
        from .fixtures import set_skip_hosts
        set_skip_hosts(skip_hosts)
    _exporter = _Exporter(_config)
    from . import threads
    threads.install()
    if capture_http:
        from . import capture
        capture.install()


def flush() -> None:
    """Send every finished span now. Call before a short-lived process exits.

    Example:
    ```python
    from playback import flush
    flush()  # Send queued spans before process exit.
    ```

    """
    if _exporter is not None:
        _exporter.drain()


def shutdown() -> None:
    """Flush, stop the exporter and remove HTTP capture.

    Example:
    ```python
    from playback import shutdown
    shutdown()  # Flush and stop the exporter.
    ```

    """
    global _config, _exporter
    if _exporter is not None:
        _exporter.stop()
    from . import capture, threads
    capture.uninstall()
    threads.uninstall()
    _config, _exporter = None, None


atexit.register(flush)


# ---------------------------------------------------------------------------------------------------- local capture

@dataclass
class RunResult:
    """Hold the return value, error, trace identity, spans, and duration for one capture.

    Example:
    ```python
    from playback import RunResult
    result = RunResult(value=3, error=None, trace_id="a" * 32, spans=[], latency_ms=1.2)
    print(result.value)
    ```

    """
    value: Any
    error: BaseException | None
    trace_id: str | None
    spans: list[dict]
    latency_ms: float


def _resolve(value: Any) -> Any:
    """Let an eval agent be `async def`: await its coroutine on a private event loop.
    """
    if inspect.isawaitable(value):
        async def _await():
            return await value
        return asyncio.run(_await())
    return value


def capture_run(name: str, attributes: dict | None, fn: Callable[[Span], Any]) -> RunResult:
    """Run a callable in a root span and return its result and collected spans.

    Exceptions raised by `fn` are captured in the result so callers can inspect
    the trace even when the operation fails.

    Args:
        name: Operation name shown in the trace.
        attributes: Initial attributes to attach to the root span.
        fn: Callable invoked with the root span.

    Returns:
        The value, exception, trace ID, serialized spans, and elapsed time.

    Example:
        ```python
        from playback import capture_run

        result = capture_run("score", {}, lambda root: 42)
        print(result.value, result.trace_id)
        ```
    """

    collector: list[Span] = []
    token = _CTX.set(replace(_CTX.get(), span=None, collector=collector))
    root: Span | None = None
    value, error = None, None
    try:
        with span(name, attributes, root=True) as s:
            root = s
            value = _resolve(fn(s))
    except Exception as e:
        error = e
    finally:
        _CTX.reset(token)
    latency = (root.end_ms - root.start_ms) if root and root.end_ms else 0.0
    return RunResult(value=value, error=error, trace_id=root.trace_id if root else None,
                     spans=[x.to_dict() for x in collector], latency_ms=latency)


@contextmanager
def replaying(replay: Any) -> Iterator[Any]:
    """Use a fixture replay object for HTTP calls in the current context.

    Args:
        replay: Fixture replay object exposed to HTTP capture.
    Yields:
        The span, call record, or replay value yielded by this context manager.
    Example:
    ```python
    from playback import replaying
    with replaying(replay_fixture):
        call_recorded_http_service()
    ```

    Args:
        replay: Fixture replay object exposed to HTTP capture.

    """
    from . import threads
    threads.install()  # a recorded tool called from a thread must not reach the real system
    token = _CTX.set(replace(_CTX.get(), replay=replay))
    try:
        yield replay
    finally:
        _CTX.reset(token)
