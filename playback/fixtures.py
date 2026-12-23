"""Record and replay HTTP exchanges and tool results.

An HTTP fixture is a JSON object stored on an HTTP span under the attribute `playback.fixture`:

    {"method": "GET", "url": "http://.../orders/TS-10007", "durationMs": 3.1,
     "request":  {"headers": {...secrets redacted...}, "body": ""},
     "response": {"status": 200, "reason": "OK", "headers": {...}, "bodyEncoding": "utf8" | "base64", "body": "..."}}

A tool fixture (0.2) is stored on a tool span under `playback.tool_fixture` by pb.recorded_tool / run_tool / arun_tool:

    {"tool": "get_customer", "arguments": {"customer_id": "C-17"}, "durationMs": 4.2,
     "result": {...}}                                   # or, if the tool raised:
     "error": {"type": "LookupError", "module": "builtins", "message": "...", "args": [...]}}

When fixtures are read back from a trace, a fixture recorded *inside* a recorded tool is tagged "parentTool": <name>.
"""
from __future__ import annotations

import json
import os
import threading
from typing import Any
from collections.abc import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .hashing import canonical, sha256

# Body keys whose VALUES are ignored when matching and redacted when stored (case-insensitive).
SECRET_BODY_KEYS = ["authorization", "api_key", "apikey", "password", "token", "access_token", "secret", "client_secret"]
SENSITIVE_HEADERS = {"authorization", "cookie", "set-cookie", "x-api-key", "x-playback-key", "proxy-authorization"}
DROP_REQUEST_HEADERS = {"traceparent", "tracestate"}
DROP_RESPONSE_HEADERS = {"content-encoding", "content-length", "transfer-encoding", "connection", "keep-alive"}

# Hosts that are never recorded or replayed. They stay LIVE so that a prompt or model change actually reaches the model,
# while the tool side stays frozen. Calls to them are still traced as HTTP spans.
# An entry matches the host and its subdomains ("openai.azure.com" covers "myres.openai.azure.com"); an entry with a
# port ("127.0.0.1:11434") matches only that host:port, so a local model server can be live while a local tool API on
# another port is still replayed.
DEFAULT_SKIP_HOSTS = [
    "api.anthropic.com", "api.openai.com", "openai.azure.com", "generativelanguage.googleapis.com", "api.mistral.ai",
    "api.groq.com", "api.cohere.com", "api.together.xyz", "openrouter.ai", "api.x.ai", "api.deepseek.com",
]
"""Hosts that remain live when HTTP recording and replay are enabled.

Example:
    ```python
    from playback import DEFAULT_SKIP_HOSTS

    print("api.openai.com" in DEFAULT_SKIP_HOSTS)
    ```
"""


def _env_live_hosts() -> list[str]:
    """Read additional hosts that must stay live from the environment."""
    return [h.strip().lower() for h in os.environ.get("PLAYBACK_LIVE_HOSTS", "").split(",") if h.strip()]


_skip_hosts = [*DEFAULT_SKIP_HOSTS, *_env_live_hosts()]


def set_skip_hosts(hosts: Iterable[str]) -> None:
    """Replace the hosts excluded from HTTP recording and replay.

    Args:
        hosts: Host names or host-and-port values to keep live.

    Example:
        ```python
        from playback import set_skip_hosts

        set_skip_hosts(["api.example.test"])
        ```
    """
    global _skip_hosts
    _skip_hosts = [h.lower() for h in hosts]


def add_live_hosts(*hosts: str) -> None:
    """Keep model gateway hosts live during recording and replay.

    Args:
        *hosts: Host names, host-and-port values, or full URLs to keep live.

    Example:
        ```python
        from playback import add_live_hosts

        add_live_hosts("llm.example.test", "127.0.0.1:11434")
        ```
    """
    for h in hosts:
        h = (urlsplit(h).netloc if "://" in h else h).strip().lower()
        if h and h not in _skip_hosts:
            _skip_hosts.append(h)


def live_hosts() -> list[str]:
    """Return the hosts currently excluded from recording and replay.

    Returns:
        A copy of the live host list.

    Example:
        ```python
        from playback import live_hosts

        current_hosts = live_hosts()
        ```
    """
    return list(_skip_hosts)


def is_skipped(host: str | None, netloc: str | None = None) -> bool:
    """Check whether an HTTP host is configured to remain live.

    Args:
        host: Parsed host name, or ``None`` when unavailable.
        netloc: Optional host and port; defaults to ``host``.

    Returns:
        Whether the host exactly matches or is a subdomain of a configured entry.
    """
    host = (host or "").lower()
    netloc = (netloc or host).lower()
    for h in _skip_hosts:
        if ":" in h:
            if netloc == h:
                return True
        elif host == h or host.endswith("." + h):
            return True
    return False


def redact_headers(headers: dict, drop: set[str] = DROP_REQUEST_HEADERS) -> dict:
    """Remove transient headers and redact sensitive header values.

    Args:
        headers: Header names and values from a request or response.
        drop: Header names to omit entirely.

    Returns:
        A lower-case header mapping with sensitive values redacted.
    """
    out = {}
    for k, v in headers.items():
        lk = k.lower()
        if lk in drop:
            continue
        out[lk] = "[REDACTED]" if lk in SENSITIVE_HEADERS else v
    return out


def clean_response_headers(headers: dict) -> dict:
    """Remove response headers that can make a replayed body inconsistent.

    Args:
        headers: Response header names and values.

    Returns:
        A cleaned response header mapping with secrets redacted.
    """
    return redact_headers(headers, DROP_RESPONSE_HEADERS)


def _map_keys(value: Any, keys: set[str], fn) -> Any:
    if isinstance(value, list):
        return [_map_keys(v, keys, fn) for v in value]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k.lower() in keys:
                r = fn(k, v)
                if r is not _DROP:
                    out[k] = r
            else:
                out[k] = _map_keys(v, keys, fn)
        return out
    return value


_DROP = object()


def redact_body(body: str) -> str:
    """Redact secret values in a JSON request body before it is stored.

    Args:
        body: Request body text, possibly containing JSON.

    Returns:
        JSON with sensitive values redacted, or the original text if it is not JSON.
    """
    if not body:
        return ""
    try:
        return json.dumps(_map_keys(json.loads(body), set(SECRET_BODY_KEYS), lambda k, v: "[REDACTED]"))
    except ValueError:
        return body


def normalize_url(url: str, ignore_query_params: Iterable[str] = ()) -> str:
    """Normalize URL details that should not distinguish recorded requests.

    Args:
        url: Request URL to normalize.
        ignore_query_params: Query parameter names excluded from the result.

    Returns:
        URL with normalized scheme and host, sorted query, and no fragment.
    """
    parts = urlsplit(url)
    ignore = set(ignore_query_params)
    query = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in ignore)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", urlencode(query), ""))


def fixture_key(method: str, url: str, body: str | None, *, ignore_query_params: Iterable[str] = (),
                ignore_body_keys: Iterable[str] = ()) -> str:
    """Build the matching key shared by a live request and its recording.

    Request headers are excluded so authentication changes do not affect fixture
    selection; secret body fields are excluded for the same reason.

    Args:
        method: HTTP method.
        url: Request URL.
        body: Optional request body text.
        ignore_query_params: Query parameter names excluded from matching.
        ignore_body_keys: JSON body keys excluded at any nesting depth.

    Returns:
        Stable hash for the normalized request.

    Example:
        ```python
        from playback import fixture_key

        key = fixture_key("GET", "https://example.test/items", None)
        ```
    """
    ignore = {k.lower() for k in [*SECRET_BODY_KEYS, *ignore_body_keys]}
    body_part = body or ""
    if body_part:
        try:
            body_part = canonical(_map_keys(json.loads(body_part), ignore, lambda k, v: _DROP))
        except ValueError:
            pass
    return sha256(f"{method.upper()} {normalize_url(url, ignore_query_params)}\n{body_part}")


def tool_key(name: str, arguments: Any, ignore_args: Iterable[str] = ()) -> str:
    """Build a matching key for a live tool call and its recording.

    Secret keys and ignored argument names do not affect matching at any depth.

    Args:
        name: Tool name.
        arguments: Tool arguments to canonicalize.
        ignore_args: Argument names excluded from matching.

    Returns:
        Stable hash for the normalized tool call.

    Example:
        ```python
        from playback import tool_key

        key = tool_key("lookup", {"customer_id": "C-17"})
        ```
    """
    ignore = {k.lower() for k in [*SECRET_BODY_KEYS, *ignore_args]}
    return sha256(f"TOOL {name}\n{canonical(_map_keys(arguments, ignore, lambda k, v: _DROP))}")


def redact_arguments(arguments: Any) -> Any:
    """Redact secret-looking values before tool arguments are recorded.

    Args:
        arguments: Tool argument value, usually a JSON-compatible mapping.

    Returns:
        A copy with sensitive values replaced by ``[REDACTED]``.
    """
    return _map_keys(arguments, set(SECRET_BODY_KEYS), lambda k, v: "[REDACTED]")


# Set on a fixture returned by Replay.next / next_tool when it was served again by on_exhausted="repeat-last".
REPEAT_FLAG = "_repeat"
# Keys that describe how a fixture was served, not what was recorded. Never stored back into a fixture.
SERVE_KEYS = ("spanId", REPEAT_FLAG, "parentTool")


def served_markers(span, hit: dict) -> dict:
    """Mark a replayed span with its source and repeat status.

    Args:
        span: Span to annotate with replay metadata.
        hit: Fixture selected to answer the request.

    Returns:
        Fixture data without keys that describe how it was served.
    """
    span.set_attribute("playback.replayed", True)
    if hit.get("spanId"):
        span.set_attribute("playback.replay.source", hit["spanId"])
    if hit.get(REPEAT_FLAG):
        span.set_attribute("playback.replay.repeat", True)
    return {k: v for k, v in hit.items() if k not in SERVE_KEYS}


class ReplayMiss(Exception):
    """Signal that replay encountered a request with no matching recording.

    This exception stays distinct from network errors so ordinary network error
    handling cannot hide a changed agent request.

    Example:
        ```python
        from playback import ReplayMiss

        try:
            raise ReplayMiss("no matching fixture")
        except ReplayMiss as miss:
            print(miss)
        ```
    """


class Replay:
    """Serve recorded HTTP responses and tool results to an agent.

    Fixtures that share a key are served in recorded order ("same call twice, different answers" replays
    faithfully). Once a queue is exhausted the last response repeats (on_exhausted="repeat-last", default) or
    the call is a miss (on_exhausted="error"). A miss raises ReplayMiss (on_miss="error", default) or goes to the
    network / runs the tool (on_miss="passthrough").

    Tool options:
        tools="prefer"     (default) a recorded tool result is served without running the tool function
        tools="off"        ignore tool recordings; the tool runs and HTTP-level replay underneath applies (0.1 behaviour)
        strict_tools=True  a recorded tool with NO recording of that tool name at all is a miss, instead of running
                           the function (which, for a database or MCP tool, would reach the real system)

    Args:
        fixtures: HTTP fixture records, served in their recorded order.
        tool_fixtures: Recorded tool results, served by tool name and arguments.
        on_miss: ``error`` raises ``ReplayMiss``; ``passthrough`` lets the call run live.
        on_exhausted: ``repeat-last`` reuses the last match; ``error`` records a miss.
        ignore_query_params: URL query keys ignored when matching HTTP fixtures.
        ignore_body_keys: JSON request keys ignored when matching HTTP fixtures.
        tools: ``prefer`` serves tool fixtures; ``off`` runs tools normally.
        strict_tools: Treat an unrecorded tool name as a replay miss.

    Example:
        ```python
        from playback import Replay

        fixture = {
            "method": "GET",
            "url": "https://example.test/orders/TS-10007",
            "request": {"body": ""},
            "response": {"status": 200, "body": "{\\"status\\": \\"ready\\"}"},
        }
        replay = Replay([fixture])
        response = replay.next("GET", fixture["url"], "")
        ```
    """

    def __init__(self, fixtures: list[dict], *, tool_fixtures: Iterable[dict] = (), on_miss: str = "error",
                 on_exhausted: str = "repeat-last", ignore_query_params: Iterable[str] = (),
                 ignore_body_keys: Iterable[str] = (), tools: str = "prefer", strict_tools: bool = False):
        if tools not in ("prefer", "off"):
            raise ValueError('Replay(tools=...) must be "prefer" or "off"')
        self.on_miss = on_miss
        self.on_exhausted = on_exhausted
        self.tools = tools
        self.strict_tools = strict_tools
        self._key_opts = {"ignore_query_params": tuple(ignore_query_params), "ignore_body_keys": tuple(ignore_body_keys)}
        self._queues: dict[str, dict] = {}
        self._tools: dict[str, list[dict]] = {}
        self._tool_used: set[tuple[str, int]] = set()
        self._lock = threading.Lock()
        tool_fixtures = list(tool_fixtures)
        self.total = len(fixtures) + len(tool_fixtures)
        self.hits = 0
        self.misses: list[str] = []
        for f in fixtures:
            key = fixture_key(f["method"], f["url"], (f.get("request") or {}).get("body", ""), **self._key_opts)
            self._queues.setdefault(key, {"items": [], "idx": 0})["items"].append(f)
        for f in tool_fixtures:
            self._tools.setdefault(f["tool"], []).append(f)

    @classmethod
    def from_options(cls, fixtures: list[dict], options: dict | None, tool_fixtures: Iterable[dict] = ()) -> "Replay":
        """Create a replay instance from an optional configuration mapping.

        Args:
            fixtures: HTTP fixture records to serve.
            options: Optional replay settings accepted by the constructor.
            tool_fixtures: Recorded tool results to serve.

        Returns:
            Configured replay instance.
        """
        return cls(fixtures, tool_fixtures=tool_fixtures, **(options or {}))

    def _shadowed(self, f: dict) -> bool:
        """Recorded inside a recorded tool that replay serves directly: that tool's body does not run, so the fixture
        is expected to stay unused."""
        return self.tools == "prefer" and bool(f.get("parentTool"))

    def serves_tool(self, name: str) -> bool:
        """Determine whether a tool call must consult recorded results.

        Args:
            name: Tool name to check.

        Returns:
            Whether the call is replay-controlled, including strict missing-tool cases.
        """
        if self.tools == "off":
            return False
        return name in self._tools or self.strict_tools

    def next_tool(self, name: str, arguments: Any, ignore_args: Iterable[str] = ()) -> dict | None:
        """Return the next matching result for a recorded tool call.

        Args:
            name: Tool name to match.
            arguments: Arguments used to select a matching fixture.
            ignore_args: Argument keys excluded from fixture matching.

        Returns:
            Matching fixture, or ``None`` when the call is a replay miss.
        """
        ignore = tuple(ignore_args)
        want = tool_key(name, arguments, ignore)
        with self._lock:
            items = self._tools.get(name, [])
            matching = [i for i, f in enumerate(items) if tool_key(name, f.get("arguments"), ignore) == want]
            for i in matching:
                if (name, i) not in self._tool_used:
                    self._tool_used.add((name, i))
                    self.hits += 1
                    return items[i]
            if matching and self.on_exhausted == "repeat-last":
                self.hits += 1
                return {**items[matching[-1]], REPEAT_FLAG: True}
            self.misses.append(f"TOOL {name} {canonical(arguments)[:200]}")
            return None

    def next(self, method: str, url: str, body: str) -> dict | None:
        """Return the next HTTP fixture matching a request.

        Args:
            method: Request method.
            url: Request URL.
            body: Request body text.

        Returns:
            Matching fixture, or ``None`` when the request is a replay miss.
        """
        with self._lock:
            q = self._queues.get(fixture_key(method, url, body, **self._key_opts))
            if q:
                if q["idx"] < len(q["items"]):
                    self.hits += 1
                    q["idx"] += 1
                    return q["items"][q["idx"] - 1]
                if self.on_exhausted == "repeat-last":
                    self.hits += 1
                    return {**q["items"][-1], REPEAT_FLAG: True}
            self.misses.append(f"{method.upper()} {url}")
            return None

    def stats(self) -> dict:
        """Summarize fixture hits, misses, unused recordings, and total recordings.

        HTTP and tool fixtures are counted together. HTTP calls inside a tool
        served directly from its recording are not counted as unused.

        Returns:
            Mapping with hits, misses, unused, and total fields.
        """
        with self._lock:
            unused = sum(1 for q in self._queues.values() for f in q["items"][q["idx"]:] if not self._shadowed(f))
            unused += sum(1 for name, items in self._tools.items() for i, f in enumerate(items)
                          if (name, i) not in self._tool_used and not self._shadowed(f))
            return {"hits": self.hits, "misses": list(self.misses), "unused": unused, "total": self.total}


def _parent_tools(spans: list[dict]) -> dict[str, str]:
    """spanId -> name of the nearest ANCESTOR span that carries a tool fixture (only for spans that have one)."""
    by_id = {s.get("spanId"): s for s in spans if s.get("spanId")}
    out: dict[str, str] = {}
    for s in spans:
        seen = set()
        p = by_id.get(s.get("parentSpanId"))
        while p is not None and p.get("spanId") not in seen:
            seen.add(p.get("spanId"))
            raw = (p.get("attributes") or {}).get("playback.tool_fixture")
            if raw:
                try:
                    out[s.get("spanId")] = json.loads(raw)["tool"]
                except (ValueError, KeyError, TypeError):
                    pass
                break
            p = by_id.get(p.get("parentSpanId"))
    return out


def _from_spans(spans: list[dict], attribute: str) -> list[dict]:
    parents = _parent_tools(spans)
    out = []
    for s in sorted(spans, key=lambda s: s["startMs"]):
        raw = (s.get("attributes") or {}).get(attribute)
        if raw:
            try:
                f = json.loads(raw)
            except ValueError:
                continue
            f.pop("parentTool", None)  # recomputed from this trace's structure
            if s.get("spanId") in parents:
                f["parentTool"] = parents[s["spanId"]]
            if s.get("spanId"):
                f["spanId"] = s["spanId"]  # the recorded span; replay marks served calls with it. Ignored by matching
            out.append(f)
    return out


def fixtures_from_spans(spans: list[dict]) -> list[dict]:
    """Extract HTTP fixtures from span dictionaries in call order.

    Args:
        spans: Local or server-stored span dictionaries.

    Returns:
        HTTP fixture records found on the spans.

    Example:
        ```python
        from playback import fixtures_from_spans

        fixtures = fixtures_from_spans([])
        ```
    """
    return _from_spans(spans, "playback.fixture")


def tool_fixtures_from_spans(spans: list[dict]) -> list[dict]:
    """Extract recorded tool results from span dictionaries in call order.

    Args:
        spans: Local or server-stored span dictionaries.

    Returns:
        Recorded tool fixture records found on the spans.

    Example:
        ```python
        from playback import tool_fixtures_from_spans

        results = tool_fixtures_from_spans([])
        ```
    """
    return _from_spans(spans, "playback.tool_fixture")
