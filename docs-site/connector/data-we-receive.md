---
title: Data we receive
---

# Data we receive

This page reproduces the connector repository's statement of what the connector sends to the Playback app and shows how to inspect each request locally.

--8<-- "playback-connector/DATA_WE_RECEIVE.md"

## Inspecting requests with --log-wire

`--log-wire` wraps the connector's server client and prints every request to stderr before it is sent, in the form `[wire] <METHOD> <url> <json body>`. The body is truncated to 4000 characters in the log and masked with the same `scrub()` patterns used for console output. The real request is sent unmodified.

Use it to audit the heartbeat, claim, events and finish requests while the connector runs.

`--no-output` sends no job console output at all. The app then shows "output not shared"; status, exit code, progress and the result summary are still sent. See [Connector security](security.md) and [How the connector works](how-it-works.md).
