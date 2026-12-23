---
title: Playback Connector
---

# Playback Connector

The Playback Connector runs next to your code and lets the hosted Playback app start replays, dataset recordings and experiments in your environment.

## What it is for

The hosted Playback app never runs your agent. A connector sits next to your code (a laptop, a CI machine or a container), makes outbound requests only to the server you point it at, and claims jobs that people start in the app's UI. It runs each job with the same `playback-eval` commands you would type, streams the output back and reports the result.

The connection is outbound HTTPS to `--server`, authenticated with a project API key that has scope `write`. Nothing connects in to your machine. Only the eval configs you name with `--config` can be run: a job carries a config name, never a file path or code.

## When you need it

You need the connector only when you use a hosted Playback app and want to start replays, dataset recordings or experiments from its UI. It is not needed to use the SDK, the local server or the dashboard. The connector source is open to read: `playback_connector/connector.py` and `playback_connector/scrub.py`.

## Install

```text
python -m pip install playback-connector
```

The package requires Python 3.10 or later and depends on `playback>=0.2.0`, so it also installs the SDK. It provides the `playback-connector` console script.

## Quick start

```text
playback-connector --server https://your-app --key pb_your_key --config refund-desk=eval_config.py --once
```

- `--config NAME=PATH` is required and repeatable. It is an allow-list: each path must exist, and the name must be non-empty and use only allowed characters. Jobs can name only configs you listed.
- `--server` and `--key` fall back to `PLAYBACK_INGEST_URL` and `PLAYBACK_API_KEY`. The command loads `.env` automatically, like the other commands.
- The key must be a project API key with scope `write`.
- `--name` sets the name shown for this machine; it defaults to the host name.
- `--once` handles at most one job and then exits, or exits after the first claim when no job is waiting; use it for CI and tests.
- `--no-output` sends no job console output to the app.
- `--log-wire` prints each request, with its masked body, to stderr before it is sent.

See the [command line reference](../reference/cli/playback-connector.md), [How the connector works](how-it-works.md), [Data we receive](data-we-receive.md), [Connector security](security.md) and [Configuration](../reference/configuration.md).
