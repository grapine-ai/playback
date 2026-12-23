---
title: How Playback works
---

# How Playback works

This page explains the Playback loop and which parts run in your agent, the local server and the dashboard.

![Diagram of the Playback loop: a run is traced, its HTTP and tool calls are recorded as fixtures, experiments replay the fixtures while the model stays live, CI gates compare results and monitors watch production.](../assets/diagrams/loop.svg)

## The loop

Playback has these stages:

- **Trace** - instrument the agent with spans and export them to the local server. See [Instrument your agent](../guides/instrument-your-agent.md).
- **Record** - HTTP requests and non-HTTP tool calls inside spans are saved as fixtures on the trace. See [Recording and fixtures](recording.md).
- **Replay** - a recorded trace answers HTTP and tool calls from its fixtures, deterministically, while the model stays live. See [Replay](replay.md).
- **Evaluate** - experiments run dataset items in trials and score them. See [Experiments and statistics](experiments.md).
- **Check a change** - saved runs replay against an agent marked `@pb.agent`, from the dashboard or `playback-eval check`. See [From failing run to passing regression test](../guides/first-regression-test.md).
- **Gate CI** - thresholds and paired comparisons turn an experiment into an exit code. See [Gates and CI](gates.md).
- **Monitor** - production traces are compared with each agent's own baseline and failed runs become draft tests. See [Monitors and suggestions](monitors.md).

## What runs where

- **Agent process** - imports `playback`, creates spans in a `ContextVar`, installs the HTTP capture adapters and exports finished spans as OTLP/JSON to `<server>/v1/traces`. Without `pb.init()`, spans are still created for local evaluation but nothing is exported.
- **Local server process** - `playback-server` (or `python -m playback.server`) serves OTLP ingest at `POST /v1/traces`, the REST API under `/api/` and the dashboard HTML at `/`. It keeps state in memory and snapshots it to `db.json` in the data directory (the `data/` directory beside the package, or the `--data-dir` path), or keeps nothing on disk with `--memory`.
- **Experiment and CLI process** - `playback-eval run` loads the eval config locally, runs the agent in this process, reads datasets and recordings from the server API and posts each experiment to `POST /api/experiments`.
- **Dashboard** - served by the same server at `/`; it opens on Runs and calls the REST API from the browser. See [Local dashboard](../guides/dashboard.md).

## What is recorded and what stays live

HTTP requests and responses made inside an active span are stored as fixtures on their HTTP span. Non-HTTP tool calls are recorded at the tool level with `@pb.recorded_tool`, `pb.run_tool` or `pb.arun_tool`, which store the result or exception as a tool fixture.

Model calls stay live. The provider API hosts in `DEFAULT_SKIP_HOSTS` and the endpoint resolved by `playback.providers` are added to the live-host list, so they are traced as HTTP spans but never recorded or replayed. This lets a changed prompt or model reach the model while the tool and HTTP side remains frozen.

![Diagram: in both modes the agent and model run live. In replay, backend calls are answered from recorded fixtures and the backend is not called; in live mode, calls go to the real backend, which must be running and whose writes persist.](../assets/diagrams/replay-vs-live.svg)

Raw sockets, `http.client` used directly, database drivers, gRPC and subprocesses are not intercepted at the HTTP layer. Record those tools with the tool-level helpers described in [Recording and fixtures](recording.md).
