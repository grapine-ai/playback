---
title: Gates and CI
---

# Gates and CI

This page explains how `playback-eval run` turns thresholds and regression comparisons into an exit code for CI.

## Gate options

The `run` sub-command accepts these gate options:

| Option | Effect |
|---|---|
| `--fail-on-regression` | Fail the gate when the paired comparison finds a significant regression |
| `--min SCORER=RATE` | Require a minimum pass rate for a scorer; repeatable; merges into the config `thresholds` and an explicit `--min` wins for the same scorer |
| `--baseline LABEL\|exp_id` | Choose the baseline experiment by label or `exp_...` ID |
| `--json` | Print only one JSON document to stdout; progress and summaries go to stderr |
| `--result-file PATH` | Global option; write a JSON summary of the command result, including `exitCode` |

The global `--server` and `--key` options select the server and request key. Each `--min` value is parsed as a float rate from 0 to 1 in the form `SCORER=RATE`.

## Threshold gates

`evaluate_gates(summary, comparison, minimums=..., fail_on_regression=...)` evaluates each minimum:

- If the named scorer is absent from the summary, the failure is `threshold: scorer "<name>" not found`.
- If the scorer has `n == 0`, it is skipped with no failure. If the scorer was disabled (for example `llm_judge` with `JUDGE_ENABLED` off), the CLI also prints `(threshold for <name> not applied: the scorer is disabled)`.
- If the rate is below the floor, the failure is `threshold: <name> <pct> < required <pct>`.

Baseline lookup works as follows: a `--baseline` value that starts with `exp_` is loaded directly by experiment ID. Any other `--baseline` value selects experiments with the same name, dataset and that label, excluding the current experiment. Without `--baseline`, lookup selects experiments with the same name and dataset, excludes the current experiment and excludes experiments with the current label. If no baseline is found, no comparison is performed and `--fail-on-regression` has nothing to fail on.

## Regression gates

`--fail-on-regression` needs a comparison. Any scorer whose verdict is `"regression"` produces this failure:

```text
regression: <name> <regressions> item(s) regressed, <improvements> improved (McNemar p=<p>)
```

Only a significant regression fails the gate: the comparison's McNemar test must give `p < 0.05`. An improvement or `"no significant change"` does not fail.

## Exit codes and gate output

- `0`: success, including no gate failures.
- `1`: one or more gate failures, or an eval config that could not be loaded (missing `config`/`CONFIG` or missing required keys `name`/`agent`/`scorers`; `load_config` raises `SystemExit` with a message and Python exits 1). For gate failures the CLI prints `GATE FAILED:` to stderr followed by one `  - <failure>` line per failure.
- `2`: usage or runtime error, such as bad arguments, a server or API error, missing `playback.input` on `replay`, or an unexpected exception caught by `entrypoint`.

When a gate applies and passes, the CLI prints `Gate passed.`. With `--json`, stdout carries one JSON document with the keys `id`, `summary`, `comparison`, `fails`, `baselineId` and `passed`. `--result-file` writes the result summary with `fails`, `summary`, `links` and `exitCode` for the connector.

## Recording the gate on the server

When at least one threshold or `--fail-on-regression` is active, the CLI makes a best-effort `POST /api/experiments/<id>/gate` with `{baseline, passed, fails, failOnRegression, minimums}`. Errors from that request are ignored and never change the exit code. The server stores the `gate` object on the experiment so the dashboard can show it.

See [Gate a pull request in CI](../guides/ci-gating.md), [Exit codes](../reference/exit-codes.md) and [Experiments and statistics](experiments.md).
