---
title: Replay
---

# Replay

This page explains how `Replay` answers recorded HTTP and tool calls, what a `ReplayMiss` means and why model calls stay live.

## The Replay object

`Replay` holds recorded HTTP fixtures and tool fixtures and serves one matching result at a time:

```text
Replay(fixtures, *, tool_fixtures=(), on_miss="error", on_exhausted="repeat-last",
       ignore_query_params=(), ignore_body_keys=(), tools="prefer", strict_tools=False)
```

- `Replay.from_options(fixtures, options, tool_fixtures=())` builds a replay from a config dictionary.
- `replay.next(method, url, body)` returns the next matching HTTP fixture or `None`.
- `replay.next_tool(name, arguments, ignore_args=())` returns the next matching tool fixture or `None`.
- `replay.stats()` returns `{"hits": int, "misses": list, "unused": int, "total": int}`.

Use a replay object inside `with pb.replaying(replay):` so HTTP capture answers calls from it. The evaluator creates one `Replay.from_options` per trial from the dataset item's recorded trace.

```python
import playback as pb
from playback import Replay

replay = Replay([], on_exhausted="repeat-last")
with pb.replaying(replay):
    pass
print(replay.stats())
```

A replay applies to the current context, including threads started from it with `threading.Thread` or `ThreadPoolExecutor`. It does not reach other processes.

## What is captured, and what is not

- **HTTP:** calls inside a trace through `urllib`, `requests` (any session), `httpx` and `httpx2` (sync and async, which covers the official `anthropic` and `openai` SDKs), `urllib3` (including `boto3`) and `aiohttp`.
- **Not captured at the HTTP level:** raw sockets, `http.client` used directly, gRPC, database drivers, subprocesses, and streaming request bodies (including aiohttp `FormData`). Wrap those tools in `@pb.recorded_tool`.
- **Large and streaming responses:** responses over 256 KB are not recorded. Streaming responses are buffered while capturing.
- **aiohttp:** replay returns a `ReplayedClientResponse`, which has the common API but is not an `aiohttp.ClientResponse` for `isinstance`.
- **Time is not replayed.** An agent that compares dates with `date.today()` gives different answers next week. Take "now" from a tool response or inject a clock.
- **Caches inside your agent** can hide a call: a value served from an in-process cache leaves no fixture. Trace cache hits as tool calls.
- **Secrets:** `authorization`, `cookie` and `x-api-key` headers, and body keys such as `api_key`, `password`, `token` and `secret`, are redacted in stored fixtures and ignored for matching. **Response bodies are stored as they are**, so protect the server with `PLAYBACK_API_KEY` and keep `data/` private.

## Matching, order and exhaustion

A call is matched by method, normalised URL (with the query sorted) and canonical JSON body, minus secret keys and any `ignore_query_params` or `ignore_body_keys`. Headers are ignored. A recorded tool is matched by its name and canonical JSON arguments.


Fixtures that share the same key are served in recorded order, so two identical calls with different answers replay faithfully.

When a key's queue is exhausted:

- `on_exhausted="repeat-last"` (the default) repeats the last response and sets `playback.replay.repeat` on the span.
- `on_exhausted="error"` records a miss.

When no fixture matches:

- `on_miss="error"` (the default) raises `ReplayMiss` from the HTTP capture or tool helper.
- `on_miss="passthrough"` lets the call run live, marks the span `playback.replay.passthrough` and records the new exchange if recording is enabled.

An attempted request with no match stays on its span as JSON in `playback.replay_miss`; an attempted tool call stays on its span in `playback.tool_replay_miss`. The real request or tool result is still available to scorers through `ScoreContext`.

## Reading a ReplayMiss

A `ReplayMiss` has one of these messages:

- `playback replay: no recorded fixture for <METHOD> <url>`
- `playback replay: no recorded result for tool <name>(<json>)`

`ReplayMiss` is deliberately not an `OSError`, `URLError`, `requests` or `httpx` exception, so ordinary network error handling cannot hide a changed request. A broad handler such as `except Exception` still catches it, so evaluations and checks also fail any trial that had a miss, under the `replay_miss` scorer. `on_miss="passthrough"` is not a miss. It means the agent made a call with no matching recording: the URL, query, body or tool arguments changed, the agent made a new call, the queue was exhausted with `on_exhausted="error"`, a tool has recordings but not for these arguments, or `strict_tools=True` and the tool has no recording of that name.

`ReplayMiss` is how a changed agent fails loudly. Fix it by re-recording the item, by loosening matching with `ignore_query_params`, `ignore_body_keys` or `ignore_args`, or deliberately by using `on_miss="passthrough"`.

## Recorded tool results and ReplayedToolError

- `tools="prefer"` (the default) returns a recorded tool result without running the tool function.
- `tools="off"` ignores tool recordings; the tool runs and HTTP-level replay underneath still applies.
- A tool with recordings but not for these arguments is a miss.
- `strict_tools=True` treats a tool that has no recording of that name at all as a miss. Otherwise the function runs live and its span gets `playback.replay.ran_live`.
- A recorded exception is re-raised as its original class when that class can be imported. Otherwise Playback raises `ReplayedToolError` with the message `"<original type>: <original message>"`.

## Strict replay

The CLI option `--strict-replay` (runner option `strict_replay=True`) makes an item with no recorded trace an error instead of running it live with a warning. The error message is `item <id> has no recorded trace; run "dataset record" first or drop --strict-replay`. This is separate from `Replay(strict_tools=True)`, which governs tool calls inside a trial that is already replaying.

## Why the model call stays live

Model provider hosts are in the live-host list and the configured provider endpoint is added to it automatically. Add a model server you call another way with `pb.add_live_hosts("llm.mycorp.internal", "127.0.0.1:11434")` or `PLAYBACK_LIVE_HOSTS`; an entry with a port matches only that port. A prompt or model change therefore reaches the model while the HTTP and tool fixtures stay frozen. Models are not recorded or replayed; see [Recording and fixtures](recording.md) and [Use any OpenAI-compatible model](../guides/model-providers.md).
