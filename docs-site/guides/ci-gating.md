---
title: Gate a pull request in CI
---

# Gate a pull request in CI

This guide shows a complete GitHub Actions job that starts a local Playback server, runs an experiment and fails the pull request check when the gate fails.

## Workflow

```yaml
name: playback-gate

on:
  pull_request:

jobs:
  eval:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Install Playback
        run: python -m pip install playback
      - name: Run experiment gate
        run: |
          playback-server --memory &
          SERVER_PID=$!
          trap 'kill "$SERVER_PID" 2>/dev/null || true' EXIT
          for _ in $(seq 1 30); do
            if curl -fsS http://127.0.0.1:4318/api/health >/dev/null; then
              break
            fi
            sleep 0.2
          done
          playback-eval --server http://127.0.0.1:4318 run eval_config.py --label main
          playback-eval --server http://127.0.0.1:4318 run eval_config.py --label "pr-${{ github.sha }}" --baseline main --fail-on-regression --min correct_decision=0.9
```

This job assumes that `eval_config.py` exists in the repository and defines an experiment with a scorer named `correct_decision`. Replace that name and the `0.9` floor with your own scorer and threshold.

The in-memory server (`playback-server --memory`) starts with no datasets or recordings. The first `playback-eval run` creates the baseline experiment `main` in that same server; the second runs the same config with the `pr-<sha>` label and compares against it. For replay, your config needs recorded traces, so either record or push a dataset to this server before the gate step, or use a self-contained inline `items` list; an item without a `traceId` runs live and logs a warning. GitHub Actions runs the step with `bash -e`, so a nonzero exit from either `playback-eval` command fails the job.

## Reading a gate failure

Exit code 1 fails the build. The step log shows the experiment summary first, including each scorer's pass rate and 95% confidence interval, then the paired comparison lines with `REGRESSION`, `IMPROVEMENT` or `NO SIGNIFICANT CHANGE` verdicts and any regressed item IDs. The end of the log shows stderr with `GATE FAILED:` followed by one line per failure:

- `threshold: <scorer> <rate> < required <rate>` when a `--min` floor was missed
- `regression: <scorer> N item(s) regressed, M improved (McNemar p=0.xxxx)` when `--fail-on-regression` found a significant regression

Exit code 2 means a usage or runtime problem, such as a missing `eval_config.py`, an unreachable server or bad options; it is not a gate failure. See [Exit codes](../reference/exit-codes.md) and [Gates and CI](../concepts/gates.md).

## Local run

Start the server in one terminal and run the two experiments in another:

```text
playback-server --memory
playback-eval --server http://127.0.0.1:4318 run eval_config.py --label main
playback-eval --server http://127.0.0.1:4318 run eval_config.py --label candidate --baseline main --fail-on-regression --min correct_decision=0.9
```

Use [Configuration](../reference/configuration.md) to set `PLAYBACK_API_KEY` and other environment variables for the server and the CLI.
