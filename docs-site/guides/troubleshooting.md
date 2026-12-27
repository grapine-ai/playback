---
title: Troubleshooting
---

# Troubleshooting

This page lists common Playback failures with their cause and fix.

## Nothing shows in the dashboard

### Cause

The server is not running or the agent points somewhere else. `pb.init()` exports to `PLAYBACK_INGEST_URL` or its `endpoint` argument, default `http://localhost:4318`; the dashboard is at `http://127.0.0.1:4318`.

Other causes:

- `pb.init()` was never called: spans are still created for local evaluation but nothing is exported.
- The process exited before the exporter sent its batch. The exporter sends every `flush_interval` (1.0 second) or at 100 spans and flushes at interpreter exit, but a process ended abruptly or before the batch drains can lose spans.
- Trace export failed quietly. Export and HTTP error diagnostics are printed to stderr only when `PLAYBACK_LOG_LEVEL` is set to any non-empty value. A 401 from the server appears in that output and is not retried; transient failures (429/5xx, connection errors) are retried for up to five minutes before the batch is dropped.
- The dashboard **Runs** list hides test runs by default. The `experiment` query parameter defaults to `exclude`, which hides experiment and replayed traces; normal production traces still appear.

### Fix

Start `playback-server` and check `GET http://127.0.0.1:4318/api/health`. Call `pb.init()` and `pb.flush()` or `pb.shutdown()` at the end of the process. Set `PLAYBACK_LOG_LEVEL=1` to see export errors. To show experiment or replayed traces, use `GET /api/traces?experiment=include` or `experiment=only`.

## A 401 from the server

### Cause

Starting the server with `PLAYBACK_API_KEY` or `--key` enables authentication on every API and ingest request. Clients must send the same key: `ServerClient` and the CLI send `x-playback-key` from `--key` or `PLAYBACK_API_KEY`, and `pb.init()` sends its `api_key` argument or `PLAYBACK_API_KEY`. A missing or different key returns HTTP 401 with `{"error": "missing or invalid x-playback-key"}`, and `ServerClient` adds the hint `(the server has auth on: set PLAYBACK_API_KEY or pass --key to the CLI)`.

The dashboard also asks for the key when auth is on. It shows `This server needs an API key.` and keeps the entered key in this browser only.

### Fix

Use the same key everywhere: pass `--key` to `playback-eval` or `playback-connector`, set `PLAYBACK_API_KEY` for agents and the CLI, or pass `api_key=` to `pb.init()`. Enter the key in the dashboard prompt if it asks. On a trusted network you can instead start the server without a key. See [Configuration](../reference/configuration.md).

## Port already in use

### Cause

Another `playback-server` process owns the port. The server reports:

```text
port <n> on <host> is already in use (is another server already running?). Stop it, or choose another port with PORT=<n>.
```

On Windows the server binds exclusively so a second server cannot share the port; on other systems the bind raises as well. `playback-server` catches `PortInUseError`, prints the message to stderr and exits with code 1.

### Fix

Stop the other server, or pass `--port <n>` or set `PORT=<n>` to use another port. `--port 0` asks the operating system for a free port. See [Exit codes](../reference/exit-codes.md).

## ReplayMiss

### Cause

A `ReplayMiss` has one of two messages:

- `playback replay: no recorded fixture for <METHOD> <url>`
- `playback replay: no recorded result for tool <name>(<json>)`

It means the agent made an HTTP or tool call with no matching recording. Common reasons are a changed URL, query, body or tool arguments, a new call, a queue exhausted with `on_exhausted="error"`, or a tool with `strict_tools=True` and no recording of that name. The attempted call is kept on the span as `playback.replay_miss` or `playback.tool_replay_miss`. `ReplayMiss` is intentionally not an `OSError`, `URLError` or HTTP client exception, so normal network error handling does not hide it.

### Fix

Re-record the item (`playback-eval dataset record` or replay the run), adjust matching with `ignore_query_params`, `ignore_body_keys` or `ignore_args`, or deliberately allow live calls with `on_miss="passthrough"` in the replay options. See [Replay](../concepts/replay.md) and [Build a dataset from real runs](datasets-from-runs.md).

## A scorer shows 0% because it applied to no items

### Cause

A scorer that applied to no item has `n == 0` and is printed as `n/a  (did not apply to any item)`, not as a pass rate; in the summary its stored rate is zero. Typical causes are `contains_expected` on items with no `expected` value, `llm_judge` switched off with `JUDGE_ENABLED` false or returning `None`, any scorer returning `None`, or a judge returning `None` for an item whose agent raised an error. A disabled scorer is left out of the run. Threshold gates skip a scorer with `n == 0` and do not fail; if the scorer was disabled the CLI prints `(threshold for <name> not applied: the scorer is disabled)`.

### Fix

Set `expected` values on the dataset items, enable the judge with `JUDGE_ENABLED=true` and judge model settings, or use a scorer that applies to your outputs. Check whether the result is `n/a` (the scorer applied to no item) or `0%` (it applied and every trial failed). See [Experiments and statistics](../concepts/experiments.md) and [Use any OpenAI-compatible model](model-providers.md).

## Tests pass offline but not live

### Cause

Offline evaluations replay recorded HTTP and tool fixtures, but model calls stay live by design. In live mode (`--live`, or an item with no recorded `traceId`), the agent also calls your real tools and services. Differences between an offline run and a live run can come from changed tools or backend data, network, auth or rate limits, time-dependent code (`date.today()` is not replayed), caches and the model itself. This is expected behaviour, not a Playback bug.

### Fix

Use replay for deterministic regression detection and run live trials intentionally when you need real dependencies. Record against a stable sandbox or staging environment, and re-record the item when a tool or its data changes. Keep the model, prompt and configuration the same when comparing runs. See [Replay](../concepts/replay.md), [Recording and fixtures](../concepts/recording.md) and [Experiments and statistics](../concepts/experiments.md).

## A check passes but the real backend was called

**Cause:** the call was made in another process (`multiprocessing`, a subprocess, a task queue), by a tool that does not use HTTP and is not marked, or from a thread when `pb.init()` had not been called.

**Fix:** mark the hand-off or tool with `@pb.recorded_tool`, or call `pb.init()` at start-up, then record the test again. See [Add Playback to your agent](add-to-your-agent.md#before-you-rely-on-a-check).
