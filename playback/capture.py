"""Intercept supported HTTP clients to record responses and serve them during replay.

Installed by init(). Adapters:
  * urllib (standard library)  - patches urllib.request.OpenerDirector.open, which urlopen() and openers go through
  * requests (if installed)    - patches requests.adapters.HTTPAdapter.send
  * httpx (if installed)       - patches httpx.HTTPTransport.handle_request and AsyncHTTPTransport.handle_async_request
  * httpx2 (if installed)      - the same two methods on httpx2 (recent openai SDKs use it)
                                 (this is also what the official `anthropic` and `openai` SDKs use; their hosts are on
                                 the live-host list, so model calls are traced but never recorded or replayed)
  * urllib3 (if installed, 0.2) - patches urllib3.connectionpool.HTTPConnectionPool.urlopen: PoolManager, botocore /
                                 boto3 and other SDKs built directly on urllib3. `requests` also runs on urllib3; a
                                 call already being captured by another adapter is not captured twice.
  * aiohttp (if installed, 0.2) - patches aiohttp.ClientSession._request (get/post/request, `async with`). In replay
                                 the response is a ReplayedClientResponse, not an aiohttp.ClientResponse.

Calls made OUTSIDE an active span go straight through untouched. Not captured: raw sockets, http.client used directly,
database drivers, gRPC, subprocesses. For those, record at the tool level instead (tools.py: pb.recorded_tool).
"""
from __future__ import annotations

import asyncio
import base64
import contextvars
import importlib
import io
import json
import re
from dataclasses import dataclass, field
from typing import Any
from collections.abc import Callable
from urllib.parse import urlencode, urlsplit

from . import tracing
from .fixtures import ReplayMiss, clean_response_headers, is_skipped, redact_body, redact_headers, served_markers

_TEXTUAL = re.compile(r"json|text|xml|javascript|x-www-form-urlencoded|html", re.I)
_NO_BODY = {101, 204, 205, 304}

# True while a captured call is being sent for real. A library underneath (urllib3 under requests, or urllib3's own
# redirect recursion) must then pass through, or one call would be recorded twice.
_SENDING: contextvars.ContextVar[bool] = contextvars.ContextVar("playback_sending", default=False)


@dataclass
class RawResponse:
    """A library-neutral HTTP response (fully buffered).

    Example:
        ```python
        from playback.capture import RawResponse
        raw = RawResponse(200, "OK", [("content-type", "application/json")], b"[]")
        print(raw.status, raw.body)
        ```

    """
    status: int
    reason: str
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""


def _text(v: Any) -> str:
    return v.decode("latin-1") if isinstance(v, (bytes, bytearray)) else str(v)


def _response_from_fixture(f: dict) -> RawResponse:
    r = f["response"]
    if r["status"] in _NO_BODY:
        body = b""
    elif r.get("bodyEncoding") == "base64":
        body = base64.b64decode(r.get("body", ""))
    else:
        body = (r.get("body") or "").encode("utf-8")
    return RawResponse(r["status"], r.get("reason") or r.get("statusText") or "", list((r.get("headers") or {}).items()), body)


def _should_capture(url: str) -> bool:
    if _SENDING.get() or tracing.current_context().span is None or not url.lower().startswith(("http://", "https://")):
        return False
    cfg = tracing.config()
    return not (cfg and url.startswith(cfg.base_url))  # never capture our own exports / API calls


class _Exchange:
    """Shared logic for one captured call. Used by the sync and async adapters alike.
    """

    def __init__(self, method: str, url: str, headers: dict, body: bytes | None):
        self.method = method.upper()
        self.url = url
        # Some clients (botocore) pass header names/values as bytes: store text so the fixture is valid JSON.
        self.headers = {_text(k).lower(): _text(v) for k, v in headers.items()}
        self.body_bytes = body or b""
        self.body_text = self.body_bytes.decode("utf-8", errors="replace") if self.method not in ("GET", "HEAD") else ""
        parts = urlsplit(url)
        self.host = parts.hostname or ""
        self.netloc = parts.netloc
        self.skip = is_skipped(self.host, self.netloc)
        self.t0 = 0.0

    def span_args(self) -> tuple[str, dict]:
        return f"HTTP {self.method} {self.netloc}", {
            "http.request.method": self.method, "url.full": self.url, "server.address": self.host}

    def before(self, s: tracing.Span) -> RawResponse | None:
        """Replay lookup. Returns a recorded response, raises ReplayMiss, or returns None to go live.
        """
        if self.skip:
            s.set_attribute("playback.fixture.skipped", "live_host")
        replay = None if self.skip else tracing.current_context().replay
        if replay is not None:
            hit = replay.next(self.method, self.url, self.body_text)
            if hit is not None:
                stored = served_markers(s, hit)
                s.set_attribute("playback.fixture", json.dumps(stored))  # replayed traces stay replayable
                s.set_attribute("http.response.status_code", hit["response"]["status"])
                if hit["response"]["status"] >= 400:
                    s.set_status("error", f"HTTP {hit['response']['status']}")
                return _response_from_fixture(hit)
            # Keep the attempted request on the span so scorers can still see what the agent tried to do.
            s.set_attribute("playback.replay_miss", json.dumps({"method": self.method, "url": self.url, "body": redact_body(self.body_text)}))
            if replay.on_miss != "passthrough":
                raise ReplayMiss(f"playback replay: no recorded fixture for {self.method} {self.url}")
            s.set_attribute("playback.replay.passthrough", True)  # the miss goes to the network and is recorded
        self.headers["traceparent"] = s.traceparent  # downstream services can join the trace
        self.t0 = tracing.now_ms()
        return None

    def after(self, s: tracing.Span, res: RawResponse) -> None:
        s.set_attribute("http.response.status_code", res.status)
        if res.status >= 400:
            s.set_status("error", f"HTTP {res.status}")
        cfg = tracing.config()
        if self.skip or (cfg is not None and not cfg.record_fixtures):
            return
        max_bytes = cfg.max_fixture_bytes if cfg else 262_144
        if len(res.body) > max_bytes:
            s.set_attribute("playback.fixture.skipped", "too_large")
            return
        ctype = next((v for k, v in res.headers if k.lower() == "content-type"), "")
        textual = bool(_TEXTUAL.search(ctype)) or not res.body
        s.set_attribute("playback.fixture", json.dumps({
            "method": self.method, "url": self.url, "durationMs": tracing.now_ms() - self.t0,
            "request": {"headers": redact_headers(self.headers), "body": redact_body(self.body_text)},
            "response": {
                "status": res.status, "reason": res.reason, "headers": clean_response_headers(dict(res.headers)),
                "bodyEncoding": "utf8" if textual else "base64",
                "body": res.body.decode("utf-8", errors="replace") if textual else base64.b64encode(res.body).decode(),
            },
        }))


def intercept(method: str, url: str, headers: dict, body: bytes | None,
              send: Callable[[dict], RawResponse]) -> RawResponse:
    """Capture one synchronous call. `send(headers)` performs the real request and returns a RawResponse.

    Args:
        method: HTTP method used for span names and fixture matching.
        url: Absolute HTTP URL sent by the wrapped client.
        headers: Request headers before trace context and redaction are applied.
        body: Request bytes used for fixture matching, or None when absent.
        send: Callback that sends the request with updated headers and returns a buffered response.
    Returns:
        Recorded response on a replay hit; otherwise the callback's live response.

    Example:
        ```python
        from playback.capture import RawResponse, intercept
        raw = intercept("GET", "https://example.test/items", {}, None,
                        lambda headers: RawResponse(200, "OK", [], b"[]"))
        assert raw.status == 200
        ```
    """
    ex = _Exchange(method, url, headers, body)
    name, attrs = ex.span_args()
    with tracing.span(name, attrs, kind="client") as s:
        hit = ex.before(s)
        if hit is not None:
            return hit
        token = _SENDING.set(True)
        try:
            res = send(ex.headers)
        finally:
            _SENDING.reset(token)
        ex.after(s, res)
        return res


async def intercept_async(method: str, url: str, headers: dict, body: bytes | None, send) -> RawResponse:
    """Capture an asynchronous HTTP request or return its matching replay fixture.

    Args:
        method: HTTP method used for span names and fixture matching.
        url: Absolute HTTP URL sent by the wrapped client.
        headers: Request headers before trace context and redaction are applied.
        body: Request bytes used for fixture matching, or None when absent.
        send: Async callback that sends the request and returns a buffered response.
    Returns:
        Recorded response on a replay hit; otherwise the awaited callback result.

    Example:
        ```python
        import asyncio
        from playback.capture import RawResponse, intercept_async

        async def main():
            async def send(_headers):
                return RawResponse(200, "OK", [], b"[]")
            return await intercept_async("GET", "https://example.test/items", {}, None, send)

        response = asyncio.run(main())
        ```

    """
    ex = _Exchange(method, url, headers, body)
    name, attrs = ex.span_args()
    with tracing.span(name, attrs, kind="client") as s:
        hit = ex.before(s)
        if hit is not None:
            return hit
        token = _SENDING.set(True)
        try:
            res = await send(ex.headers)
        finally:
            _SENDING.reset(token)
        ex.after(s, res)
        return res


# ---------------------------------------------------------------------------------------------------- urllib

_originals: dict[str, Any] = {}


def _install_urllib() -> None:
    import email.message
    import socket
    import urllib.error
    import urllib.request
    import urllib.response

    orig = urllib.request.OpenerDirector.open
    _originals["urllib"] = orig

    def open_(self, fullurl, data=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT):
        req = fullurl if isinstance(fullurl, urllib.request.Request) else urllib.request.Request(fullurl, data)
        if data is not None:
            req.data = data
        body = req.data
        if isinstance(body, str):
            body = body.encode()
        if (body is not None and not isinstance(body, (bytes, bytearray))) or not _should_capture(req.full_url):
            return orig(self, fullurl, data, timeout)  # streaming bodies and calls outside a trace pass through

        def send(hdrs: dict) -> RawResponse:
            req.add_unredirected_header("Traceparent", hdrs["traceparent"])
            try:
                r = orig(self, req, None, timeout)
                with r:
                    return RawResponse(r.status, r.reason or "", list(r.headers.items()), r.read())
            except urllib.error.HTTPError as e:
                return RawResponse(e.code, str(e.reason or ""), list((e.headers or {}).items()), e.read() or b"")

        res = intercept(req.get_method(), req.full_url, dict(req.header_items()), bytes(body) if body else b"", send)
        msg = email.message.Message()
        for k, v in res.headers:
            msg[k] = v
        if res.status >= 400:
            raise urllib.error.HTTPError(req.full_url, res.status, res.reason, msg, io.BytesIO(res.body))
        return urllib.response.addinfourl(io.BytesIO(res.body), msg, req.full_url, res.status)

    urllib.request.OpenerDirector.open = open_


def _uninstall_urllib() -> None:
    import urllib.request
    if "urllib" in _originals:
        urllib.request.OpenerDirector.open = _originals.pop("urllib")


# ---------------------------------------------------------------------------------------------------- requests

def _install_requests() -> None:
    try:
        import requests
        from requests.adapters import HTTPAdapter
        from requests.structures import CaseInsensitiveDict
        from requests.utils import get_encoding_from_headers
    except ImportError:
        return
    orig = HTTPAdapter.send
    _originals["requests"] = orig

    def send_(self, request, **kwargs):
        body = request.body
        if isinstance(body, str):
            body = body.encode()
        if (body is not None and not isinstance(body, (bytes, bytearray))) or not _should_capture(request.url):
            return orig(self, request, **kwargs)
        holder: dict = {}

        def send(hdrs: dict) -> RawResponse:
            request.headers["traceparent"] = hdrs["traceparent"]
            r = orig(self, request, **kwargs)
            content = r.content  # buffer it
            holder["response"] = r
            return RawResponse(r.status_code, r.reason or "", list(r.headers.items()), content)

        res = intercept(request.method, request.url, dict(request.headers), bytes(body or b""), send)
        if "response" in holder:
            return holder["response"]
        r = requests.Response()
        r.status_code, r.reason, r.url, r.request = res.status, res.reason, request.url, request
        r.headers = CaseInsensitiveDict(dict(res.headers))
        r._content = res.body
        r.encoding = get_encoding_from_headers(r.headers)
        return r

    HTTPAdapter.send = send_


def _uninstall_requests() -> None:
    if "requests" in _originals:
        from requests.adapters import HTTPAdapter
        HTTPAdapter.send = _originals.pop("requests")


# ---------------------------------------------------------------------------------------------------- httpx, httpx2

def _install_httpx(module: str = "httpx") -> None:
    """Patch an httpx-style client. `httpx2` (used by recent openai SDKs) keeps httpx's transport API, so one hook
    serves both; each module is patched independently and only if it is installed.
    """
    try:
        httpx = importlib.import_module(module)
    except ImportError:
        return
    if module in _originals:
        return
    orig_sync = httpx.HTTPTransport.handle_request
    orig_async = httpx.AsyncHTTPTransport.handle_async_request
    _originals[module] = (orig_sync, orig_async)

    def build(request, res: RawResponse):
        return httpx.Response(res.status, headers=res.headers, content=res.body, request=request)

    def handle(self, request):
        url = str(request.url)
        if not _should_capture(url):
            return orig_sync(self, request)
        body = request.read()
        holder: dict = {}

        def send(hdrs: dict) -> RawResponse:
            request.headers["traceparent"] = hdrs["traceparent"]
            r = orig_sync(self, request)
            content = r.read()
            holder["response"] = r
            return RawResponse(r.status_code, r.reason_phrase, list(r.headers.items()), content)

        res = intercept(request.method, url, dict(request.headers), body, send)
        return holder.get("response") or build(request, res)

    async def handle_async(self, request):
        url = str(request.url)
        if not _should_capture(url):
            return await orig_async(self, request)
        body = await request.aread()
        holder: dict = {}

        async def send(hdrs: dict) -> RawResponse:
            request.headers["traceparent"] = hdrs["traceparent"]
            r = await orig_async(self, request)
            content = await r.aread()
            holder["response"] = r
            return RawResponse(r.status_code, r.reason_phrase, list(r.headers.items()), content)

        res = await intercept_async(request.method, url, dict(request.headers), body, send)
        return holder.get("response") or build(request, res)

    httpx.HTTPTransport.handle_request = handle
    httpx.AsyncHTTPTransport.handle_async_request = handle_async


def _uninstall_httpx(module: str = "httpx") -> None:
    if module in _originals:
        httpx = importlib.import_module(module)
        httpx.HTTPTransport.handle_request, httpx.AsyncHTTPTransport.handle_async_request = _originals.pop(module)


# ---------------------------------------------------------------------------------------------------- urllib3

_URLLIB3_POSITIONAL = ("retries", "redirect", "assert_same_host", "timeout", "pool_timeout", "release_conn", "chunked",
                       "body_pos", "preload_content", "decode_content")
_REBUILT_DROP = {"content-encoding", "transfer-encoding", "content-length"}


def _pool_url(pool: Any, url: str) -> str:
    if url.lower().startswith(("http://", "https://")):
        return url  # absolute form (proxies)
    host = pool.host or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    default = 443 if pool.scheme == "https" else 80
    port = f":{pool.port}" if pool.port and pool.port != default else ""
    return f"{pool.scheme}://{host}{port}{url if url.startswith('/') else '/' + url}"


def _install_urllib3() -> None:
    try:
        from urllib3._collections import HTTPHeaderDict
        from urllib3.connectionpool import HTTPConnectionPool
        from urllib3.response import HTTPResponse
    except ImportError:
        return
    orig = HTTPConnectionPool.urlopen
    _originals["urllib3"] = orig

    def urlopen(self, method, url, body=None, headers=None, *args, **kw):
        kw.update(zip(_URLLIB3_POSITIONAL, args))
        full = _pool_url(self, url)
        if isinstance(body, str):
            body = body.encode()
        if (body is not None and not isinstance(body, (bytes, bytearray))) or kw.get("chunked") or not _should_capture(full):
            return orig(self, method, url, body, headers, **kw)  # streaming bodies and calls outside a trace pass through
        preload = kw.get("preload_content", True)
        req_headers = dict(headers if headers is not None else self.headers)

        def send(hdrs: dict) -> RawResponse:
            h = {**req_headers, "traceparent": hdrs["traceparent"]}
            r = orig(self, method, url, body, h, **{**kw, "preload_content": False, "decode_content": True})
            try:
                data = r.read(decode_content=True)
            finally:
                r.release_conn()
            return RawResponse(r.status, r.reason or "", list(r.headers.items()), data)

        res = intercept(method, full, req_headers, bytes(body) if body else b"", send)
        # The body is already decoded and fully read: hand back a fresh response with matching headers.
        out = HTTPHeaderDict()
        for k, v in res.headers:
            if k.lower() not in _REBUILT_DROP:
                out.add(k, v)
        out["content-length"] = str(len(res.body))
        return HTTPResponse(body=io.BytesIO(res.body), headers=out, status=res.status, reason=res.reason,
                            preload_content=preload, decode_content=False, request_method=method, request_url=full)

    HTTPConnectionPool.urlopen = urlopen


def _uninstall_urllib3() -> None:
    if "urllib3" in _originals:
        from urllib3.connectionpool import HTTPConnectionPool
        HTTPConnectionPool.urlopen = _originals.pop("urllib3")


# ---------------------------------------------------------------------------------------------------- aiohttp

class _ReplayStream:
    """Minimal stand-in for aiohttp's StreamReader (`response.content`) over a recorded body.
    """

    def __init__(self, data: bytes):
        self._buf = io.BytesIO(data)
        self._size = len(data)

    async def read(self, n: int = -1) -> bytes:
        return self._buf.read(n if n is not None and n >= 0 else -1)

    async def readany(self) -> bytes:
        return self._buf.read()

    async def readline(self) -> bytes:
        return self._buf.readline()

    async def readexactly(self, n: int) -> bytes:
        b = self._buf.read(n)
        if len(b) < n:
            raise asyncio.IncompleteReadError(b, n)
        return b

    def at_eof(self) -> bool:
        return self._buf.tell() >= self._size

    def iter_chunked(self, n: int):
        async def gen():
            while True:
                b = self._buf.read(n)
                if not b:
                    return
                yield b
        return gen()

    def iter_any(self):
        return self.iter_chunked(65536)

    def __aiter__(self):
        async def lines():
            while True:
                line = self._buf.readline()
                if not line:
                    return
                yield line
        return lines()


class ReplayedClientResponse:
    """Adapt a buffered recorded response to aiohttp's response interface.
    It exposes status, headers, URL, content type, body readers, and async context-manager methods.
    (read / readline / iter_chunked / iter_any / async for), release(), close(), and `async with`.

    It is NOT an aiohttp.ClientResponse, so `isinstance(resp, aiohttp.ClientResponse)` is False in replay.

    Args:
        method: HTTP method recorded for the response.
        url: Parsed URL associated with the original request.
        res: Buffered status, headers, reason, and body returned by the fixture.

    Example:
        ```python
        from playback.capture import ReplayedClientResponse
        response = ReplayedClientResponse("GET", URL("https://example.test"), raw_response)
        print(response.status)
        ```
    """

    def __init__(self, method: str, url: Any, res: RawResponse):
        import aiohttp
        from multidict import CIMultiDict, CIMultiDictProxy
        self.method = method.upper()
        self.url = self.real_url = url
        self.status = res.status
        self.reason = res.reason
        self.headers = CIMultiDictProxy(CIMultiDict(res.headers))
        self._body = res.body
        self.content = _memory_stream(res.body)
        self.history: tuple = ()
        self.closed = False
        self.request_info = aiohttp.RequestInfo(url, self.method, CIMultiDictProxy(CIMultiDict()), url)
        ctype = self.headers.get("content-type", "application/octet-stream")
        self.content_type = ctype.split(";")[0].strip().lower()
        m = re.search(r"charset=([\w-]+)", ctype, re.I)
        self.charset = m.group(1) if m else None

    @property
    def ok(self) -> bool:
        """Return whether the recorded response status is below 400.

        Returns:
            True for successful or redirect responses; false for client/server errors.

        """
        return self.status < 400

    async def read(self) -> bytes:
        """Return the complete buffered response body.

        Returns:
            Response body bytes; no network read occurs during replay.

        """
        return self._body

    async def text(self, encoding: str | None = None, errors: str = "strict") -> str:
        """Decode the buffered body using an explicit, response, or UTF-8 encoding.

        Args:
            encoding: Codec name; defaults to the response charset or UTF-8.
            errors: Unicode decoding error policy, passed to ``bytes.decode``.
        Returns:
            Decoded response body text.

        """
        return self._body.decode(encoding or self.charset or "utf-8", errors)

    async def json(self, *, encoding: str | None = None, loads: Callable = json.loads,
                   content_type: str | None = "application/json") -> Any:
        """Decode the buffered response as JSON after checking its content type.

        Args:
            encoding: Optional codec passed to ``text`` before parsing.
            loads: JSON parser callable; defaults to ``json.loads``.
            content_type: Expected MIME type; set to None to skip MIME validation.
        Returns:
            Parsed JSON value, or None for an empty body.
        Raises:
            ContentTypeError: Response MIME type does not match the requested JSON content type.

        """
        import aiohttp
        if content_type:
            ok = (self.content_type == "application/json" or self.content_type.endswith("+json")) \
                if content_type == "application/json" else content_type in self.content_type
            if not ok:
                raise aiohttp.ContentTypeError(self.request_info, self.history, status=self.status, headers=self.headers,
                                               message=f"Attempt to decode JSON with unexpected mimetype: {self.content_type}")
        text = (await self.text(encoding)).strip()
        return loads(text) if text else None

    def raise_for_status(self) -> None:
        """Raise aiohttp's response error when the recorded status is 400 or higher.

        Raises:
            ClientResponseError: The response status indicates a client or server failure.

        """
        if self.status >= 400:
            import aiohttp
            raise aiohttp.ClientResponseError(self.request_info, self.history, status=self.status, message=self.reason,
                                              headers=self.headers)

    def release(self) -> None:
        """Release is a no-op because the response body is already buffered.
        """
        pass

    def close(self) -> None:
        """Mark this buffered response closed for aiohttp-compatible callers.
        """
        self.closed = True

    async def wait_for_close(self) -> None:
        """Return immediately because there is no live response stream to close.
        """
        pass

    async def __aenter__(self) -> "ReplayedClientResponse":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.release()

    def __repr__(self) -> str:
        return f"<ReplayedClientResponse({self.url}) [{self.status} {self.reason}]>"


def _memory_stream(data: bytes) -> Any:
    """A real aiohttp StreamReader already holding `data` (so aiohttp's own code and yours see the usual type), or a
    minimal stand-in if this aiohttp version's StreamReader cannot be built that way.
    """
    try:
        from aiohttp.base_protocol import BaseProtocol
        from aiohttp.streams import StreamReader
        loop = asyncio.get_running_loop()
        sr = StreamReader(BaseProtocol(loop), max(len(data), 2 ** 16), loop=loop)
        if data:
            sr.feed_data(data)
        sr.feed_eof()
        return sr
    except Exception:
        return _ReplayStream(data)


def _aiohttp_body(session: Any, kw: dict) -> bytes | None:
    """The request body as bytes, or None when its type is not supported (streams, FormData): then pass through.
    """
    data, js = kw.get("data"), kw.get("json")
    if js is not None and data is None:
        return getattr(session, "_json_serialize", json.dumps)(js).encode()
    if data is None:
        return b""
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if isinstance(data, str):
        return data.encode()
    if isinstance(data, dict) or (isinstance(data, (list, tuple)) and all(isinstance(x, tuple) and len(x) == 2 for x in data)):
        return urlencode(data, doseq=True).encode()
    return None


def _install_aiohttp() -> None:
    try:
        import aiohttp
        from yarl import URL
    except ImportError:
        return
    orig = aiohttp.ClientSession._request
    _originals["aiohttp"] = orig

    async def _request(self, method, str_or_url, **kw):
        try:
            url = self._build_url(str_or_url) if hasattr(self, "_build_url") else URL(str_or_url)
            if kw.get("params"):
                url = url.extend_query(kw["params"]) if hasattr(url, "extend_query") else url.update_query(kw["params"])
        except Exception:
            return await orig(self, method, str_or_url, **kw)
        body = _aiohttp_body(self, kw)
        upgrade = any(str(k).lower() == "upgrade" for k in dict(kw.get("headers") or {}))
        if body is None or upgrade or kw.get("read_until_eof") is False or not _should_capture(str(url)):
            # unsupported bodies, WebSocket upgrades (ws_connect) and open-ended streams pass through untouched
            return await orig(self, method, str_or_url, **kw)
        rfs = kw.pop("raise_for_status", None)
        if rfs is None:
            rfs = getattr(self, "_raise_for_status", False)
        req_headers = {**dict(getattr(self, "_default_headers", None) or {}), **dict(kw.get("headers") or {})}
        holder: dict = {}

        async def send(hdrs: dict) -> RawResponse:
            h = {**dict(kw.get("headers") or {}), "traceparent": hdrs["traceparent"]}
            # raise_for_status is applied after recording, so error statuses are recorded like any other response.
            r = await orig(self, method, str_or_url, **{**kw, "headers": h, "raise_for_status": False})
            content = await r.read()
            # read() drained the network stream; serve `r.content` from memory, exactly as replay does.
            r.content = _memory_stream(content)
            holder["response"] = r
            return RawResponse(r.status, r.reason or "", list(r.headers.items()), content)

        res = await intercept_async(method, str(url), req_headers, body, send)
        resp = holder.get("response") or ReplayedClientResponse(method, url, res)
        if rfs:
            if callable(rfs):
                await rfs(resp)
            else:
                resp.raise_for_status()
        return resp

    aiohttp.ClientSession._request = _request


def _uninstall_aiohttp() -> None:
    if "aiohttp" in _originals:
        import aiohttp
        aiohttp.ClientSession._request = _originals.pop("aiohttp")


# ---------------------------------------------------------------------------------------------------- public

_installed = False


def install() -> None:
    """Install supported urllib and optional HTTP-client adapters for capture and replay.

    Example:
        ```python
        from playback.capture import install
        install()
        ```

    """
    global _installed
    if _installed:
        return
    _install_urllib()
    _install_requests()
    _install_httpx("httpx")
    _install_httpx("httpx2")
    _install_urllib3()
    _install_aiohttp()
    _installed = True


def uninstall() -> None:
    """Remove installed adapters and restore each supported client's original methods.

    Example:
        ```python
        from playback.capture import uninstall
        uninstall()
        ```

    """
    global _installed
    _uninstall_urllib()
    _uninstall_requests()
    _uninstall_httpx("httpx")
    _uninstall_httpx("httpx2")
    _uninstall_urllib3()
    _uninstall_aiohttp()
    _installed = False


__all__ = ["install", "uninstall", "intercept", "intercept_async", "RawResponse", "ReplayMiss", "ReplayedClientResponse"]
