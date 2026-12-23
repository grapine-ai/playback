---
title: Wire protocol
---

# Wire protocol

This page lists the HTTP endpoints Playback's SDK, CLI and local server exchange and the request and response shapes each uses.

## Common rules

Playback speaks JSON over HTTP. The base URL comes from `PLAYBACK_INGEST_URL` or `--server`, default `http://localhost:4318`.

When the server has an API key (`PLAYBACK_API_KEY` or `--key`), every route except `OPTIONS`, `/`, `/index.html`, `/favicon.ico`, `/fonts/inter-tight.woff2` and `/fonts/jetbrains-mono.woff2` requires it. Clients send the header `x-playback-key: <key>`; the server also accepts `Authorization: Bearer <key>` or the query parameter `key`. The `?key=` query form is supported for compatibility but is discouraged because credentials in URLs can leak through logs, proxies and shell history; use the `x-playback-key` header instead. A missing or wrong key returns HTTP 401 with `{"error": "missing or invalid x-playback-key"}`.

Responses carry `access-control-allow-origin: *`, `access-control-allow-headers: *` and `access-control-allow-methods: *`. Errors use `{"error": "<message>"}` with the status code.

- Unknown routes return 404 with `{"error": "no route for METHOD path"}`.
- An invalid JSON body returns 400 with `{"error": "invalid body: <detail>"}`.
- A body larger than 100,000,000 bytes returns 413 with `{"error": "body too large"}`.
- A request with `Content-Encoding: gzip` has its body decompressed before JSON decoding.
- `OPTIONS` on any path returns 204.
- `GET /` and `GET /index.html` return the dashboard HTML with status 200.
- `GET /favicon.ico` returns 204.
- `GET /fonts/inter-tight.woff2` and `GET /fonts/jetbrains-mono.woff2` return the bundled Inter Tight and JetBrains Mono WOFF2 fonts with content type `font/woff2`; any other `/fonts/...` path returns 404.

`ServerClient` sends `content-type: application/json` and `x-playback-key`, with a 60-second timeout. It decodes JSON and returns `{}` for an empty body. Failures raise `ServerError` with `<METHOD> <path> -> <code>: <error>`; a 401 adds the hint ` (the server has auth on: set PLAYBACK_API_KEY or pass --key to the CLI)`. An unreachable server raises ``cannot reach the playback server at <base> (<reason>). Is it running? Start it with `python -m playback.server`, or point PLAYBACK_INGEST_URL / --server at it.``

## Trace ingest

`POST /v1/traces` accepts an OTLP/HTTP JSON envelope:

- `resourceSpans[]`, each with `resource.attributes` and `scopeSpans[]` (or the legacy `instrumentationLibrarySpans[]`)
- each scope has `spans[]` with `traceId`, `spanId`, optional `parentSpanId`, `name`, `kind`, `startTimeUnixNano`, `endTimeUnixNano`, `attributes`, `events` and `status`
- attributes are a list of `{key, value}` where `value` carries `stringValue`, `intValue`, `doubleValue`, `boolValue`, `arrayValue` or `kvlistValue`
- events carry `timeUnixNano`, `name` and `attributes`
- status code 2 or `STATUS_CODE_ERROR` means error, 1 or `STATUS_CODE_OK` means ok, and anything else means unset

A gzip-compressed request (`Content-Encoding: gzip`) is supported. The response is HTTP 200 with `{"partialSuccess": {}}`.

The server decodes each span into the flat shape `{traceId, spanId, parentSpanId, name, kind, startMs, endMs, attributes, events, status: {code, message}, resource}`, applies `normalize_span`, and then stores it. `normalize_span` copies `service.name` from the resource and maps known vendor fields to canonical `gen_ai.*` attributes:

- Vercel AI SDK: `ai.model.id`, `ai.model.provider`, `ai.usage.inputTokens` or `ai.usage.promptTokens`, `ai.usage.outputTokens` or `ai.usage.completionTokens`, `ai.telemetry.functionId`
- OpenInference: `llm.model_name`, `llm.token_count.prompt`, `llm.token_count.completion`

`playback.otlp.encode_spans` builds this envelope with resource `service.name` and scope name `playback`; `decode_otlp` decodes it. Any stock OpenTelemetry exporter configured for OTLP/HTTP JSON can post to `/v1/traces`. OTLP protobuf is not supported.

## REST endpoints

| Method | Path | Request | Response |
|---|---|---|---|
| `GET` | `/api/health` | none | `{"ok": true, "traces": <trace count>}` |
| `GET` | `/api/stats` | none | `traces`, `last24h`, `errorRate`, `degradedRate`, `toolErrors`, `p50Ms`, `p95Ms`, `costUsd`, `tokens`, `alerts` and `experiments` over production traces |
| `GET` | `/api/overview` | query `range` (`24h` default, `7d`, `30d` or `all`) | `stats` (same keys as `/api/stats`), `range`, `series` (`fromMs`, `toMs`, `bucketMs` and `points` with `t`, `traces`, `errorRate`, `costUsd`), `latestComparison` (null or `{baseline, candidate, verdict}`), `openAlerts` (`count` and newest three `latest`), `latestMs` (newest production trace start or 0); unknown `range` returns 400 with an error naming the allowed values |
| `GET` | `/api/pulse` | query `since` epoch milliseconds (missing defaults to 0) | `{"newTraces": <count>, "newAlerts": <count>, "latestMs": <ms>}` counting production traces with `startMs > since` and alerts with `ts > since`; an invalid, negative or non-finite `since` returns 400 with an error naming the problem |
| `GET` | `/api/traces` | query `limit` (default 50, max 500), `offset` (default 0), `experiment` (`exclude` default, `include` or `only`), `status`, `agent`, `q`, `sort` (`when` default, `duration`, `tokens`, `cost`, `spans`, `status`), `order` (`desc` default, `asc`), `from` and `to` (epoch ms, inclusive on `startMs`) | `{"total": <count>, "traces": [<summary>...]}` sorted before paging, newest first by default; `from > to` returns an empty list; invalid `sort`, `order`, `from` or `to` returns 400 with an error naming the problem or allowed values |
| `GET` | `/api/traces/<id>` | path id matched as `[0-9a-f]+` | `{"summary": <summary>, "spans": [<span>...]}` sorted by `startMs`; 404 `trace not found` |
| `GET` | `/api/traces/<id>/fixtures` | none | `{"fixtures": [<http fixture>...], "toolFixtures": [<tool fixture>...]}`; 404 `trace not found` |
| `GET` | `/api/datasets` | none | `{"datasets": [<dataset summary>...]}` with `name`, `versions` count, `version`, `hash`, `items`, `withFixtures`, `createdAt` |
| `GET` | `/api/datasets/<name>` | query `version` optional | `{"name": <name>, "version": <n>, "hash": <hash>, "createdAt": <ms>, "items": [<item>...], "versions": [<number>...]}`; 404 `dataset not found` or `version not found` |
| `PUT` | `/api/datasets/<name>` | `{"items": [<item>...]}` | Version object `{version, hash, createdAt, items}`; 400 `body must be {items: [...]}` or `duplicate item id: <id>` |
| `POST` | `/api/datasets/<name>/items` | `{"items": [<item>...]}` merged by id | Version object; same 400 errors |
| `DELETE` | `/api/datasets/<name>/items/<id>` | none | Version object with the item removed; 404 `dataset not found` or `item not found` |
| `POST` | `/api/datasets/<name>/from-trace` | `{traceId, expected}` and optional `id` | Version object; 404 `trace not found`; 422 `trace has no playback.input attribute (set it on the root span)` |
| `POST` | `/api/experiments` | `{name, scorers[], items[]}` plus optional `label`, `datasetName`, `datasetVersion`, `datasetHash`, `mode`, `trials`, `args`, `replay` | `{"id": "exp_...", "summary": <summary>}`; 400 `need name, scorers[], items[]` |
| `GET` | `/api/experiments` | query `name`, `label`, `datasetName`, `full` | `{"experiments": [...]}` newest first; `items` omitted unless `full` is truthy |
| `GET` | `/api/experiments/<id>` | path id matched as `exp_[a-z0-9]+` | Stored experiment object including `items`; 404 `experiment not found` |
| `POST` | `/api/experiments/<id>/gate` | `{baseline, passed, fails, failOnRegression, minimums}` | `{"ok": true, "gate": {baseline, passed, fails, failOnRegression, minimums, at}}`; 404 `experiment not found` |
| `GET` | `/api/compare` | query `a` and `b` experiment ids | Comparison object from `compare_experiments` plus `verdict` from `build_verdict`; 404 `experiment not found` |
| `GET` | `/api/alerts` | none | `{"alerts": [...]}` newest first |
| `POST` | `/api/monitors/check` | none | `{"new": [<alert>...]}` |
| `GET` | `/api/suggestions` | none | `{"suggestions": [...]}` |
| `POST` | `/api/suggestions/<id>/approve` | none | `{"ok": true}` or `{"ok": true, "dataset": "regressions", "itemId": <id>, "version": <n>}`; 404 `suggestion not found` |
| `POST` | `/api/suggestions/<id>/dismiss` | none | `{"ok": true}`; 404 `suggestion not found` |

A trace summary returned by `/api/traces` and `/api/traces/<id>` has `traceId`, `name`, `service`, `startMs`, `endMs`, `durationMs`, `spanCount`, `status` (`ok`, `degraded` or `error`), `errors`, `toolErrors`, `errorMessage`, `llmCalls`, `httpCalls`, `toolCalls`, `fixtures`, `toolFixtures`, `replayed`, `inputTokens`, `outputTokens`, `costUsd`, `unknownPricing`, `models`, `agent`, `session`, `user`, `version`, `environment`, `tags`, `input`, `output` and `experiment`.

A dataset item has `id`, `input`, `expected`, `hash` and optional `traceId`, `tags`, `source`, `note` and `recordError`. An experiment `summary` has `items`, `trials`, `errors`, `meanLatencyMs`, `totalCostUsd`, `totalTokens` and `scorers`, with each scorer entry holding `n`, `passes`, `rate`, `lo`, `hi` and `meanScore`. An alert has `id`, `ts`, `key`, `fingerprint`, `type`, `severity`, `group`, `message`, `value` and `traces`. A suggestion has `id`, `type`, `status`, `title`, `detail` and, for `regression-test`, `traceId`.

A comparison `verdict` has `state` (`regression`, `caution`, `safe` or `insufficient`), `headline`, sorted `regressedItems` and `improvedItems`, and `scorers` rows with `scorer`, `verdict`, `p`, `n`, `baselineRate`, `candidateRate`, `regressions`, `improvements` and `delta` (`points`, `lo` and `hi` in percentage points).

## Optional response fields and versioning

The OTLP path is `/v1/traces`; REST routes under `/api` are not versioned. There is no custom version header.

Response fields added later are optional so older and newer clients stay compatible:

- `ServerClient.recording()` treats a missing `toolFixtures` field from an older server as `[]`.
- `run_experiment` treats a missing `links` field as `{}`.
- The CLI treats a missing `links` value in the gate response as `{}` and ignores errors from the best-effort `POST /api/experiments/<id>/gate`.
- `dataset record` treats a missing `recordErrors` field as `[]`.

`POST /api/experiments/<id>/gate` is best effort from the CLI and never changes the exit code. The connector heartbeat carries `version: "1"` in its payload. The package version is `0.2.0` (`playback.__version__`).

See [Configuration](configuration.md), [Exit codes](exit-codes.md) and the [Experiments API reference](api/evals.md).
