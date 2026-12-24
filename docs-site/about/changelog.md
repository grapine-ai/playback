---
title: Changelog
---

# Changelog

This page lists changes from the SDK changelog and the connector's changelog in reverse chronological order.

## SDK changelog

--8<-- "CHANGELOG.md"

## Connector changelog

### 0.2.0

First public release. Start replays and experiments from a hosted Playback app and run them inside your own environment.

- **Your code stays with you.** The app never runs your agent.
- **Outbound HTTPS only.** Nothing connects in to your machine.
- **An allow-list, not remote code.** A job can only run an eval config you named with `--config`.
- **You choose what leaves.** `--log-wire` prints each request before it is sent, `--no-output` keeps console output local, and obvious secrets are masked. [DATA_WE_RECEIVE.md](https://github.com/grapine-ai/playback-connector/blob/main/DATA_WE_RECEIVE.md) lists every request.
