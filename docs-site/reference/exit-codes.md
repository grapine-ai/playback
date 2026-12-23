---
title: Exit codes
---

# Exit codes

This page lists the exit codes each Playback command can return.

## Exit codes by command

| Command | Code | Meaning |
|---|---|---|
| `playback-eval` | `0` | Success (the command completed; no gate failed) |
| `playback-eval` | `1` | Gate failed (a threshold or significant regression failed), or the eval config could not be loaded (missing `config`/`CONFIG`, or missing required keys `name`/`agent`/`scorers`; `load_config` raises `SystemExit` with a message, which exits 1) |
| `playback-eval` | `2` | Usage or runtime error (bad arguments from argparse, server or API errors, or missing `playback.input` on `replay`; unexpected exceptions are caught by `entrypoint` and become 2) |
| `playback-server` | `0` | Normal shutdown |
| `playback-server` | `1` | Requested port is already in use (`PortInUseError`) or startup failed |
| `playback-server` | `2` | Usage error from argparse |
| `playback-connector` | `0` | Normal shutdown or Ctrl-C; `--once` returns 0 after at most one job or after its first claim attempt |
| `playback-connector` | `2` | Usage or configuration errors reported through argparse (`ap.error`): bad options, missing API key, `--config` not in `NAME=PATH` form, or a `--config` path that does not exist |

## Where the exit codes come from

- `playback-eval run --fail-on-regression` and `--min` return 1 when a gate fails. `--json` prints the same result as JSON and still returns the same exit code. `--result-file` records `exitCode` in the JSON summary.
- `playback-eval` config loading also exits 1: `load_config()` raises `SystemExit` with a message when the config cannot be loaded, defines neither `config(ctx)` nor `CONFIG`, or is missing the required keys `name`, `agent` or `scorers`. `entrypoint()` re-raises `SystemExit`, and Python exits with status 1 for a string `SystemExit`.
- `playback-eval replay` returns 2 when the trace has no `playback.input` on its root span or the named dataset item does not exist.
- `playback-eval` argparse usage errors exit 2; server or API errors and unexpected exceptions caught by `entrypoint()` also become 2.
- `playback-server --port` returns 1 when the port is already in use; Ctrl-C or SIGTERM performs a normal shutdown and returns 0; argparse usage errors return 2.
- `playback-connector` uses `ap.error` (exit code 2) for bad options, missing API keys, `--config` values not in `NAME=PATH` form, and `--config` paths that do not exist. Normal shutdown, `--once` completion and Ctrl-C return 0.
- Uncaught runtime errors outside these paths exit with Python's default status 1. For the connector this includes an unreachable server during the initial heartbeat (called once before the retry loop) and invalid characters in a config name, which raises `ValueError` inside `_clean`.

See [Gates and CI](../concepts/gates.md) and the [command line reference](cli/index.md).
