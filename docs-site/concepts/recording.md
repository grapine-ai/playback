---
title: Recording and fixtures
---

# Recording and fixtures

This page explains which calls Playback can capture, how a fixture is identified and what is redacted before a fixture is stored.

`pb.init()` installs the HTTP capture adapters (`record_fixtures=True` by default) and sets the fixture size limit (`max_fixture_bytes`, default 262144 bytes).

## Captured HTTP clients

Playback installs an adapter for each client that is present when `pb.init()` runs:

| Client | Hook |
|---|---|
| `urllib` (standard library `urllib.request`) | `urllib.request.OpenerDirector.open` |
| `requests` (if installed) | `requests.adapters.HTTPAdapter.send` |
| `httpx` (if installed) | `httpx.HTTPTransport.handle_request` and `AsyncHTTPTransport.handle_async_request` |
| `httpx2` (if installed) | the same two methods on `httpx2` |
| `urllib3` (if installed) | `urllib3.connectionpool.HTTPConnectionPool.urlopen`, which also covers botocore and boto3 |
| `aiohttp` (if installed) | `aiohttp.ClientSession._request` |

The official `anthropic` and `openai` SDKs use `httpx2`; their hosts are live hosts, so their model calls are traced but never recorded or replayed. During replay an `aiohttp` call returns a `ReplayedClientResponse`, not an `aiohttp.ClientResponse`.

Only calls made inside an active span are captured; a call outside a span goes straight through untouched. `threading.Thread` and `ThreadPoolExecutor` carry the active span into the new thread once `pb.init()` has run. Calls to the Playback server itself are never captured. Streaming request bodies and `aiohttp` `FormData` bodies pass through uncaptured. Raw sockets, `http.client` used directly, database drivers, gRPC and subprocesses are not captured: record those tools at the tool level.

## Recording non-HTTP tools

Non-HTTP tools (databases, MCP over stdio, files and other SDKs) are recorded and replayed with the tool helpers:

- `@pb.recorded_tool("name")` decorates a sync or async function; bare `@pb.recorded_tool` uses the function name.
- `pb.run_tool(name, arguments, fn)` records one synchronous call.
- `await pb.arun_tool(name, arguments, fn)` records a call whose callback may be async.

Each call opens a normal `tool <name>` span and stores the result or the exception as a `playback.tool_fixture` attribute. The result must be JSON-able, or you pass `encode=` to convert it for storage and `decode=` to rebuild your type during replay. Use `ignore_args=` to leave volatile argument keys out of matching. `pb.tool(...)` only traces a tool call and cannot replay it, because a `with` block cannot skip its own body.

```python
import playback as pb


@pb.recorded_tool("get_customer", ignore_args=("request_id",))
def get_customer(customer_id, request_id=None):
    return {"customer_id": customer_id, "tier": "gold"}


pb.init(service_name="recording-example")
try:
    profile = get_customer("C-17")
finally:
    pb.shutdown()
```

## Fixture keys

`fixture_key(method, url, body, *, ignore_query_params=(), ignore_body_keys=())` returns the matching key for an HTTP call: a SHA-256 hex digest of the upper-case method, the normalized URL and the request body. Normalization lower-cases the scheme and host, makes an empty path `/`, sorts the query string, drops the fragment and removes the ignored query parameters. A JSON body is canonicalized with `SECRET_BODY_KEYS` and `ignore_body_keys` removed at any depth; a non-JSON body is hashed as text. Request headers are never part of the key.

`tool_key(name, arguments, *, ignore_args=())` returns a SHA-256 hex digest of `TOOL <name>` followed by the canonical JSON of `arguments`, with `SECRET_BODY_KEYS` and `ignore_args` removed at any depth.

```python
from playback import fixture_key, tool_key

http_key = fixture_key("GET", "https://api.example.test/orders/TS-10007?id=7", None)
lookup_key = tool_key("get_customer", {"customer_id": "C-17"})
```

The stored HTTP fixture is a JSON object on the `playback.fixture` span attribute:

```text
{"method": "GET", "url": "http://.../orders/TS-10007", "durationMs": 3.1,
 "request":  {"headers": {"...": "..."}, "body": ""},
 "response": {"status": 200, "reason": "OK", "headers": {"...": "..."},
              "bodyEncoding": "utf8" or "base64", "body": "..."}}
```

The stored tool fixture is a JSON object on the `playback.tool_fixture` span attribute:

```text
{"tool": "get_customer", "arguments": {"customer_id": "C-17"}, "durationMs": 4.2,
 "result": {"customer_id": "C-17", "tier": "gold"}}
```

When the tool raised, the fixture carries `"error": {"type": "LookupError", "module": "builtins", "message": "...", "args": [...]}` instead of `result`. An HTTP fixture recorded inside a recorded tool is tagged `"parentTool": "<name>"` when fixtures are read back from a trace.

## Live hosts and skip hosts

`DEFAULT_SKIP_HOSTS` lists 11 model provider hosts that stay live:

- `api.anthropic.com`
- `api.openai.com`
- `openai.azure.com`
- `generativelanguage.googleapis.com`
- `api.mistral.ai`
- `api.groq.com`
- `api.cohere.com`
- `api.together.xyz`
- `openrouter.ai`
- `api.x.ai`
- `api.deepseek.com`

A host entry matches that host and its subdomains (`openai.azure.com` covers `myres.openai.azure.com`). An entry with a port, such as `127.0.0.1:11434`, matches that host and port only.

The comma-separated `PLAYBACK_LIVE_HOSTS` variable is read when the package is imported and appended to the skip list. In code, call `pb.add_live_hosts(...)` to add hosts, `pb.set_skip_hosts(...)` to replace the list and `pb.live_hosts()` to read a copy. Resolving a model provider adds its resolved endpoint host to the live hosts automatically unless it is already skipped.

## What is stored and what is redacted

- Request headers named in `SENSITIVE_HEADERS` (`authorization`, `cookie`, `set-cookie`, `x-api-key`, `x-playback-key`, `proxy-authorization`) become `[REDACTED]`.
- `traceparent` and `tracestate` are dropped from stored request headers.
- Response headers drop `content-encoding`, `content-length`, `transfer-encoding`, `connection` and `keep-alive`, and redact the same sensitive headers.
- Values in a JSON request body for `SECRET_BODY_KEYS` (`authorization`, `api_key`, `apikey`, `password`, `token`, `access_token`, `secret`, `client_secret`) become `[REDACTED]` at any depth. A non-JSON body is kept as text.
- Tool arguments with those keys are redacted before they are stored.
- **Response bodies are stored verbatim.** Playback does not scrub response bodies.
- Status codes 101, 204, 205 and 304 are treated as bodyless by `capture.py` when a stored fixture is converted back into a response during replay; recording itself does not strip those response bodies. A response whose content type is not textual is stored with `bodyEncoding: "base64"`.
- A response larger than `max_fixture_bytes` is not recorded and its span gets `playback.fixture.skipped="too_large"`. A call to a skipped host gets `playback.fixture.skipped="live_host"`.

!!! warning "Review what you record"
    Response bodies are stored as received and can contain sensitive data. Review recorded fixtures, and set `PLAYBACK_API_KEY` when the server is reachable by others. See the [security policy](../about/security.md).
