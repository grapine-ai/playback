---
title: Monitors and suggestions
---

# Monitors and suggestions

This page explains what a monitor checks, when it raises an alert and how suggestions turn failed runs into draft tests.

## What a monitor checks

`run_checks(summaries, cfg=None)` compares each group's recent production runs with that group's earlier baseline. The defaults are in `DEFAULTS`:

| Setting | Default | Meaning |
|---|---|---|
| `window` | 20 | Most recent runs treated as recent |
| `min_baseline` | 10 | Minimum earlier runs needed for a baseline |
| `error_rate` | 0.10 | Recent error-rate threshold |
| `tool_error_rate` | 0.15 | Share of recent runs with tool or HTTP errors |
| `psi_warn` | 0.10 | Warning PSI threshold |
| `psi_alert` | 0.25 | Critical PSI threshold |
| `outlier_factor` | 1.5 | Outlier latency factor over baseline p95 |
| `outlier_min` | 2 | Minimum slow runs in the window |

Only production traces are checked; experiment and replayed traces are excluded. Runs are grouped by `agent`, else `service`, else trace name. A group needs at least `min_baseline + 5` runs, and the earlier baseline must have at least `min_baseline` runs.

The checks are:

- recent error rate above 0.10 gives a `critical` `error-rate` alert
- share of recent runs with `toolErrors > 0` above 0.15 gives a `warning` `tool-errors` alert
- PSI drift on latency and tokens above 0.10 gives a `warning` alert and above 0.25 a `critical` alert; PSI requires at least 5 values in each sample
- at least 2 recent runs slower than the baseline p95 multiplied by 1.5 gives an `info` `outliers` alert

## Alerts

An alert has the fields `id` (`al_` plus 10 random hex characters), `ts` (milliseconds), `key` (`type:group`), `fingerprint` (the latest recent trace ID), `type` (`error-rate`, `tool-errors`, `drift-latency`, `drift-tokens` or `outliers`), `severity`, `group`, `message`, `value` and `traces` (up to 10 trace IDs).

The server keeps the last 500 alerts. The same alert key and fingerprint is recorded once per window. Checks run every 60 seconds in the background (`monitor_interval=60.0`) and through `POST /api/monitors/check`. `GET /api/alerts` lists alerts newest first. Alerts are stored and printed to the server's log; the dashboard has no alerts screen.

## Suggestions

`build_suggestions` drafts suggestions from production traces:

- `regression-test`: a failed or degraded production run with a `playback.input` value becomes a draft test. The newest 25 are shown, with ID `reg:<traceId>`.
- `flaky-dependency`: a host with at least 2 failed HTTP calls across production traces. Its ID is `flaky:<host>` and it is informational.

A suggestion has `id`, `type`, `status` (`open`, `approved` or `dismissed`), `title`, `detail` and, for regression tests, `traceId`. `GET /api/suggestions` lists them.

## Approving and dismissing

Nothing is applied until a human approves it, through the API: `POST /api/suggestions/<id>/approve` or `/dismiss`.

Approving a `regression-test` adds the item `trace-<first 8 of traceId>` to dataset `regressions`, with the run's `playback.input`, `expected` unset, the `traceId` kept and `source: "suggestion"`. The response is `{"ok": true, "dataset": "regressions", "itemId": ..., "version": ...}`. Approving a `flaky-dependency` only records the approval. After approval, set the item's expected outcome.
