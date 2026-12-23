---
title: How the connector works
---

# How the connector works

This page describes the outbound requests the connector makes and what runs on your machine while it waits for jobs.

## Outbound HTTPS only

The connector makes requests only to the `--server` base URL. The hosted app is an HTTPS URL, and every request is authenticated with the project API key (`--key` or `PLAYBACK_API_KEY`), which is required. Nothing connects in to your machine.

The connector never uses a shell. Each job is launched as an argument list with `sys.executable`, and a job can only name one of the eval configs you registered with `--config`. `build_argv` validates every value from the job before building the command. The heartbeat includes `version: "1"`.

## Heartbeat and claim

The connector sends these requests:

| Request | When | Body | Response |
|---|---|---|---|
| `POST /api/connector/heartbeat` | on start and at least every 15 seconds | `connectorId`, `name`, `hostname`, `version`, `python`, `configs` list of `{name, path}` | `connectorId`, optional `pollSeconds` |
| `POST /api/connector/claim` | every poll interval, default 2.0 seconds | `{connectorId}` | `{job?}` |
| `POST /api/connector/jobs/<jid>/events` | while a job runs, at least every 5 seconds | `{lines, progress}` | `{cancel?}` |
| `POST /api/connector/jobs/<jid>/finish` | when a job ends | `{status, exitCode, result, lines}` | ignored |

A heartbeat is sent at start-up and then whenever more than 15 seconds have passed since the last beat. The reply can include `pollSeconds`, which updates the delay between claim requests. The connector ID is assigned by the server on the first heartbeat.

Each registered config path is stored as an absolute path, and the heartbeat reports it relative to the folder the connector was started in. In a claim reply, a job has a `kind` and a `config` name plus `params`:

- `replay-trace`: `traceId`, optional `label`, optional `item`, optional `set`
- `run-experiment`: `label`, optional `baseline`, `failOnRegression`, `live`, `trials`, `only`, `set`
- `record-dataset`: `dataset`, optional `only`

`build_argv` checks each value with `_clean`: it must be non-empty, no longer than its limit and use only letters, digits and `._-:/+@`; it must not start with `-`. Config names are limited to 60 characters, trace IDs to 64 and dataset item IDs to 500. It then builds `playback-eval` arguments (`replay`, `run` or `dataset record`) without credentials.

## Job events and finish

A job runs as a separate process in the folder you started the connector from:

```text
sys.executable -m playback.cli --server <base> --key <key> --result-file <tmpfile> <playback-eval argv>
```

The child environment adds `PYTHONUNBUFFERED=1`, `PLAYBACK_INGEST_URL=<base>` and `PLAYBACK_API_KEY=<key>` to your current environment. Standard output and standard error are merged.

- A line starting with `[progress] done/total` becomes the `progress` value `{done, total}`.
- Other output lines are scrubbed of secrets and capped at 2000 characters, then batched. The first batch starts with `$ playback-eval <argv>` and, with `--no-output`, a marker line saying output is not shared; with `--no-output` normal console lines are not added.
- Events are posted while output or progress accumulates, at least every 5 seconds and when the job ends. If the response contains `cancel: true`, the connector terminates the process and marks the job `cancelled`.

When the process exits, the connector reads the `--result-file` JSON, using `{}` if the file is missing or invalid, recursively scrubs its strings with `_scrub_tree`, deletes the temporary file and sends finish with:

- `status`: `cancelled` if the job was cancelled, `succeeded` when the exit code is 0 or 1, otherwise `failed`
- `exitCode`: the child process exit code
- `result`: the scrubbed result summary
- `lines`: extra finish lines, empty for a normal job

If `build_argv` rejects a job, the connector finishes it immediately as `failed` with exit code 2, result `{"error": ...}` and one output line `connector: <error>`.

## Registered configs and --once

`--config NAME=PATH` is required and repeatable. A value that is not in `NAME=PATH` form (missing `=`, or an empty name or path) reports `--config must be NAME=PATH, got <value>` through `ap.error` and exits 2. A path that does not exist reports `--config <name>: <path> does not exist` through `ap.error` and exits 2. Config-name characters are validated by `_clean` (letters, digits and `._-:/+@`, at most 60 characters, no leading `-`); an invalid name raises `ValueError`, which is uncaught and exits with Python's default status 1.

`serve()` calls `self.heartbeat()` once before the retry loop, outside `try`/`except`, so an unreachable server at startup raises `ServerError` uncaught and exits with Python's default status 1. Inside the loop, a request that fails with `ServerError` prints `[connector] <error>; retrying` to stderr and retries after the poll delay.

`--once` returns 0 after handling at most one job, or after the first claim attempt when no job is waiting. If that first claim raises `ServerError` with `--once`, the connector prints the message and returns 0 without waiting to retry. Normal shutdown on Ctrl-C returns 0.

## What runs on your machine

The connector process and its child `playback-eval` subprocesses run on your machine. Your agent code, tools, files and environment stay local. Unless `--no-output` is set, the app receives the scrubbed console output and the result summary. Traces exported by the child agent go to the server the CLI is pointed at, as with any agent. The app receives only the heartbeat, claim, events and finish requests listed in [Data we receive](data-we-receive.md).
