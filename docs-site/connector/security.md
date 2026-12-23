---
title: Connector security
---

# Connector security

This page describes the connector's secret masking, its output and key controls and how to audit its code.

## Security policy

The connector's security policy is reproduced here; read [Data we receive](data-we-receive.md) for the exact requests it makes and what each carries.

--8<-- "playback-connector/SECURITY.md:3:6"

## Secret masking

`scrub.py` masks common credential shapes with `[REDACTED]` before console text leaves the machine:

- Anthropic keys `sk-ant-...`
- OpenAI and OpenRouter style keys `sk-...`, including `sk-proj-` and `sk-or-` prefixes
- Playback keys matching `pb_<1-8 characters>_<16 or more characters>`
- AWS access key IDs `AKIA...`
- GitHub tokens with `ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_` or `github_pat_` prefixes
- Slack tokens `xox[abprs]-...`
- Google API keys `AIza...`
- `Bearer` and `Basic` credential values
- header and key-value assignments for `authorization`, `x-api-key`, `x-playback-key`, `api_key`/`api-key`, `secret`, `password`/`passwd` and `token`
- URL credentials `user:password@` become `user:[REDACTED]@`

The replacement is always `[REDACTED]`. Console output lines are scrubbed and capped at 2000 characters per line in job events. The result summary sent when a job finishes is scrubbed recursively, and the body printed by `--log-wire` is truncated and scrubbed too.

!!! warning "Masking is a safety net"
    Pattern matching recognizes common credential shapes, not every secret. Use `--no-output` to send no job console output at all.

## --no-output and API key scope

`--no-output` sends no job console output. The connector still sends the initial command marker, progress counts, status, exit code and the result summary, and the app shows "output not shared".

The API key must be a project key with scope `write`, supplied with `--key` or `PLAYBACK_API_KEY`. Without a key the connector stops with `an API key with scope write is required (--key or PLAYBACK_API_KEY)` and exit code 2. The key only authenticates outbound requests to `--server`.

The connector never uses a shell and only runs the eval files you allow-list with `--config`. Use `--log-wire` to see the requests it sends.

## Auditing the code

The connector is two source files in the connector repository:

- `playback_connector/connector.py` contains the outbound requests (heartbeat, claim, events and finish), `build_argv` and the subprocess runner.
- `playback_connector/scrub.py` contains the masking patterns.

Both use only the Python standard library plus the `playback` SDK. Read `connector.py` top to bottom: it only makes outbound requests, it has no inbound listener, it never uses a shell and it runs no code received from the server. `build_argv` validates every job value.

Inspect [Data we receive](data-we-receive.md) for the exact request list, and run the connector with `--log-wire --no-output` if you want to see the requests yourself. Masking and option tests live in the connector repository. See the [command line reference](../reference/cli/playback-connector.md) for all options.
