---
title: Home
---

# Home

Playback is a self-hosted Python toolkit that traces an LLM agent's runs, records its HTTP and tool calls as fixtures, replays them in experiments, gates CI and monitors production.

We never replay the model; we replay its world.

## The loop

1. **Trace** - instrument the agent with spans so each run has a trace, token usage and latency. See [Instrument your agent](guides/instrument-your-agent.md) and [How Playback works](concepts/overview.md).
2. **Record** - HTTP requests and non-HTTP tool calls inside spans are stored as fixtures on the trace. See [Recording and fixtures](concepts/recording.md).
3. **Replay** - experiments answer recorded HTTP and tool calls from those fixtures while the model call stays live. See [Replay](concepts/replay.md).
4. **Evaluate** - run dataset items in trials, score them, and compare a candidate with a baseline using Wilson intervals and the McNemar test. See [Experiments and statistics](concepts/experiments.md).
5. **Gate CI** - turn pass-rate thresholds and significant regressions into an exit code. See [Gates and CI](concepts/gates.md).
6. **Monitor** - watch production errors, distribution drift and latency outliers, then draft regression tests from failed runs. See [Monitors and suggestions](concepts/monitors.md).

## Install and run

```text
pip install playback
playback-server
playback-eval --help
```

Playback requires Python 3.10 or later and uses only the standard library at runtime. The `playback` package has no required dependencies; its extras are optional. It is licensed under Apache-2.0.

## Check a change

Mark the function that runs your agent with `@pb.agent`, save a run as a test in the dashboard, then press **Check my change** or run `playback-eval check`. See [Local dashboard](guides/dashboard.md).

## Where to go next

- Getting started: [Install](getting-started/install.md) and [Quickstart (5 minutes)](getting-started/quickstart.md).
- New to the workflow: [From failing run to passing regression test](guides/first-regression-test.md) - replay vs live, expected outcomes, baselines and gates, in plain words.
- Concepts: start with [How Playback works](concepts/overview.md) and follow the loop pages.
- Reference: the [command line reference](reference/cli/index.md), [Python API](reference/api/index.md), [configuration](reference/configuration.md) and [wire protocol](reference/wire-protocol.md).
- Connector: the [Playback Connector](connector/index.md) lets a hosted Playback app start jobs in your environment.

A hosted Playback app is available at https://app.getplayback.dev.
