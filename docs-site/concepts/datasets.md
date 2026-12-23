---
title: Datasets
---

# Datasets

This page explains the dataset file shape, how dataset versions change and how items link to recordings.

## Dataset files

`dataset push` accepts either a JSON list of items or an object with an `items` list. Each item has:

- `id` (optional): item identifier
- `input`: any JSON value sent to the agent
- `expected` (optional): any JSON value compared by scorers such as `contains_expected`
- `note` (optional): free text kept with the item

The server also preserves `tags`, `traceId`, `source` and `recordError` as item metadata.

```json
[
  {"id": "order-shipped", "input": "Where is order TS-10007?", "expected": "shipped", "note": "happy path"},
  {"input": {"order_id": "TS-10008"}, "expected": "refunded"},
  {"input": "Cancel order TS-10009", "expected": ["cancelled", "refund"]}
]
```

When `id` is omitted, the server derives `item-<first 8 hex characters>` from the SHA-256 of the canonical JSON of `input`. Two items that normalize to the same id fail with `duplicate item id: <id>` and HTTP status 400.

## Versions

An item's `hash` covers `{"input": input, "expected": expected}`. A dataset version's hash is the first 12 hex characters of the canonical JSON hash of the list of `[id, hash]` pairs. Changing any item's `input` or `expected` creates a new version. A metadata-only edit, such as attaching `traceId` or `recordError`, updates the current version in place. Versions start at 1.

`GET /api/datasets/<name>` returns the latest version plus a `versions` list of version numbers. Add `?version=N` to select one.

## Commands

```text
playback-eval dataset push <name> <file.json>
playback-eval dataset record <name> <eval_config.py> [--only id,id]
playback-eval dataset list
```

`dataset push` replaces the dataset contents from the file. `dataset list` prints one line per dataset in the form `name  v<version>  <items> items (<withFixtures> with fixtures)  <hash>`.

`dataset record` runs the selected items live once and writes each item's `traceId`. `--only id,id` limits the run to the named item ids. The command reports `N/M items recorded`. Agent exceptions are recorded as failures in the item's `recordError` metadata and listed in `recordErrors`, with a warning printed to stderr; the exit code stays 0.

## Which items have recordings

An item has a recording when it has a `traceId`, and `withFixtures` counts those items. The referenced trace holds the HTTP and tool fixtures for the run. Fetch them with `GET /api/traces/<traceId>/fixtures` or `ServerClient.recording(trace_id)`. Re-running `dataset record` creates fresh traces and refreshes the recordings.

See [Build a dataset from real runs](../guides/datasets-from-runs.md), [Recording and fixtures](recording.md) and [Experiments and statistics](experiments.md).
