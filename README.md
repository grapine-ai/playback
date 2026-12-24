<p align="center">
  <img src="https://raw.githubusercontent.com/grapine-ai/playback/main/.github/assets/banner.png" alt="Playback playback" width="100%">
</p>

<div align="center">

[![Tests](https://github.com/grapine-ai/playback/actions/workflows/tests.yml/badge.svg)](https://github.com/grapine-ai/playback/actions/workflows/tests.yml) [![Release](https://img.shields.io/github/v/release/grapine-ai/playback)](https://github.com/grapine-ai/playback/releases) [![PyPI](https://img.shields.io/pypi/v/playback)](https://pypi.org/project/playback/) [![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/downloads/) [![License](https://img.shields.io/badge/license-Apache--2.0-green)](https://github.com/grapine-ai/playback/blob/main/LICENSE) [![No dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)](https://github.com/grapine-ai/playback/blob/main/pyproject.toml)

<p><a href="#5-minute-quickstart">Quickstart</a> · <a href="https://docs.getplayback.dev">Documentation</a> · <a href="https://github.com/grapine-ai/playback-examples">Examples</a> · <a href="https://github.com/grapine-ai/playback/blob/main/CHANGELOG.md">Changelog</a> · <a href="https://github.com/grapine-ai/playback/blob/main/CONTRIBUTING.md">Contributing</a></p>

</div>

**Regression tests for LLM agents. Record once, replay on every change, prove it's better.**

Playback records what your agent's tools return, from HTTP APIs to databases and MCP servers. It replays those
answers in tests with the backend off, keeps the model live, and tells you with a p-value whether your prompt or model
change made the agent better or worse. It is self-hosted, and the Python library (`playback` on PyPI) has no
dependencies.

![The Playback loop: trace, record, replay, evaluate, gate CI, monitor, then run again. The model always stays live.](https://raw.githubusercontent.com/grapine-ai/playback/main/.github/assets/loop.png)

Any OpenTelemetry exporter that speaks OTLP/JSON can also send plain traces to the local server.

```bash
pip install playback
```

Python 3.10 or newer. Licensed under [Apache-2.0](https://github.com/grapine-ai/playback/blob/main/LICENSE).

**Related projects**

| Repository | What it is |
| --- | --- |
| [playback-examples](https://github.com/grapine-ai/playback-examples) | Runnable end-to-end examples: a refund-desk agent with a risky release that Playback catches, and a small order-status agent. Clone it, or `pip install playback-examples` |
| [playback-connector](https://github.com/grapine-ai/playback-connector) | Optional. Lets a hosted Playback app start replays and experiments in your own environment. Open source so you can read exactly what it sends |

The SDK, the local server and the dashboard work completely on their own. Nothing here contacts any other service.


## At a glance

- Python ≥ 3.10. **No dependencies**: the library, server and CLI use only the standard library.
  `requests`, `httpx`, `httpx2`, `urllib3` (which includes `boto3`) and `aiohttp` are captured if you have them. Tools that don't
  use HTTP, such as databases or MCP over stdio, are recorded at the tool level with `@pb.recorded_tool`. The optional `anthropic` and `openai` packages are used only by
  the example's model classes and by the LLM judge.
- **Works with Anthropic, OpenAI, OpenRouter and any OpenAI-compatible endpoint** (Groq, Together, Mistral, DeepSeek,
  xAI, Gemini, Azure OpenAI, vLLM, Ollama, LiteLLM, a company gateway). Choose one with four settings in a **`.env`
  file**: `LLM_PROVIDER`, `LLM_URL`, `LLM_API_KEY`, `LLM_MODEL`. An optional LLM judge has its own on/off switch
  (`JUDGE_ENABLED`). See [Configuration](#configuration-the-env-file).
- The test suite runs offline, with no API keys.

---

## 5-minute quickstart

```bash
pip install playback
playback-server                    # dashboard and API on http://localhost:4318
```

Then instrument your agent (full example in [Using it in your own agent](#using-it-in-your-own-agent)):

```python
import playback as pb

pb.init(service_name="my-agent")       # exports traces to the server above; does nothing if it is not running

@pb.recorded_tool                  # tools that do not use HTTP (databases, MCP, files) are recorded at the tool level
def lookup_order(order_id): ...

@pb.agent                          # lets the dashboard and `playback-eval check` run your agent
def handle(message): ...
```

Run your agent once, open a run in the dashboard, press **Save as test**, then **Check my change**.
[Add Playback to your agent](https://docs.getplayback.dev/latest/guides/add-to-your-agent/) shows every change to make and what can go wrong.
Documentation: https://docs.getplayback.dev

Want to see the whole story first, with no setup? The examples repository runs a refund-desk agent end to end in about
ten seconds, offline: production traffic, an incident, a golden dataset, a risky release that regresses 8 cases
(McNemar p = 0.0078) and fails the CI gate, and a fix that passes.

```bash
pip install playback-examples
python -m playback_examples.refund_desk.walkthrough
```

To learn the dashboard with sample data, keep `playback-server` running and use a second terminal:

```bash
python -m playback_examples.refund_desk.guided
```

Prefer to read the code? Clone [playback-examples](https://github.com/grapine-ai/playback-examples).

---


## Architecture

![Playback architecture: your agent process traces, records and replays while model calls stay live; the Playback server stores traces and serves the dashboard; the evals CLI runs your agent in replay and exits 0 or 1 for CI.](https://raw.githubusercontent.com/grapine-ai/playback/main/.github/assets/architecture.png)

| Path | What it is |
| --- | --- |
| `playback/tracing.py` | Spans, `span()` / `llm()` / `tool()` / `@traced`, the OTLP exporter, `capture_run`, `replaying` |
| `playback/capture.py` | HTTP record/replay adapters for urllib, requests, httpx and httpx2 (sync and async), urllib3 and aiohttp |
| `playback/agents.py` | `@pb.agent` and the local agent registry |
| `playback/tools.py` | Tool-level record/replay: `@recorded_tool`, `run_tool`, `arun_tool` (databases, MCP, files, any SDK) |
| `playback/fixtures.py` | HTTP and tool matching keys, secret redaction, `Replay`, the live-host list |
| `playback/otlp.py`, `hashing.py`, `stats.py`, `pricing.py`, `compare.py` | Wire format, canonical hashing, Wilson / McNemar / PSI, model prices, experiment comparison |
| `playback/server/` | HTTP server, store, trace summariser, datasets, monitors, suggestions, `ui.html` dashboard |
| `playback/evals/` | Scorers, experiment runner (`run_experiment`, `record_dataset`), REST client, CI gates |
| `playback/cli.py` | `playback-eval` command line |
| `tests/` | Unit and end-to-end tests |

---

## Using it in your own agent

This is the summary. The examples repository has two complete, tested agents to copy from.

### 1. Run the server

```bash
python -m playback.server                      # http://127.0.0.1:4318
# settings (in .env or the environment): PORT, HOST, PLAYBACK_DATA_DIR (default ./data), PLAYBACK_API_KEY (enables auth),
#   PLAYBACK_PRICING (model price overrides)
```

`pip install playback` gives you two commands: `playback-server` (this server; `--help` lists `--port`,
`--host`, `--data-dir`, `--memory`, `--key`), and `playback-eval` (datasets, recording, experiments, CI gates). Both also work as
`python -m playback.server` and `python -m playback.cli`.

### 2. Mark your agent

Save this as `agent.py`. It needs an order API at `SHOP_API_URL` (to try it with a pretend one, `pip install playback-examples` and run `python -m playback_examples.refund_desk.shop_backend`), the `LLM_*` settings in `.env` and the
`openai` or `anthropic` package for your provider.

```python
import json
import os
import re
import urllib.request

import playback as pb
from playback import providers

pb.load_env()                                       # keys, URLs and models from .env (real environment variables win)
SHOP = os.environ.get("SHOP_API_URL", "http://127.0.0.1:4100")


@pb.agent(name="order-desk")                        # one input in, one answer out; lets Playback run your agent
def handle(message):
    order_id = re.search(r"TS-\d+", message).group()
    with pb.tool("get_order", {"order_id": order_id}):              # names the step; the HTTP call is captured anyway
        with urllib.request.urlopen(f"{SHOP}/orders/{order_id}") as response:
            order = json.load(response)
    model = providers.resolve()
    prompt = f"{message}\n\nOrder: {json.dumps(order)}"
    with pb.llm(provider=model.name, model=model.model, messages=[{"role": "user", "content": prompt}]) as call:
        text, tokens_in, tokens_out, used = providers.complete(model, "You are a support agent.", prompt)
        call.record(text, input_tokens=tokens_in, output_tokens=tokens_out, model=used)
    return text


if __name__ == "__main__":
    pb.init(service_name="order-desk")              # once, at start-up
    try:
        print(handle("Where is my order TS-10001?"))
    finally:
        pb.shutdown()                               # sends what is still queued
```

Run `python agent.py`, open the run at <http://localhost:4318>, press **Save as test**, change your agent, then press
**Check my change** or run `playback-eval check`.

- `@pb.agent` traces the call, stores its input and output, and registers the function on this machine. Decorate a
  top-level function that takes one input.
- HTTP calls made with urllib, requests, httpx, httpx2, urllib3 or aiohttp are captured with no change.
- **Tools that don't use HTTP** (a database, MCP over stdio, files, gRPC) need `@pb.recorded_tool`, or
  `pb.run_tool(name, args, fn)` / `await pb.arun_tool(...)`. In replay the recorded result comes back and the function
  **does not run**:

  ```python
  import sqlite3
  from contextlib import closing

  import playback as pb

  @pb.recorded_tool("get_customer")
  def get_customer(customer_id: str) -> dict:
      with closing(sqlite3.connect("crm.db")) as db:
          db.row_factory = sqlite3.Row
          return dict(db.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone())
  ```
- For more than one-shot calls (tools, streaming, multi-turn), use your model SDK directly:
  `providers.openai_client(model)` or `providers.anthropic_client(model)` build it from the same settings.

See [Add Playback to your agent](https://docs.getplayback.dev/latest/guides/add-to-your-agent/) and
[Instrument your agent](https://docs.getplayback.dev/latest/guides/instrument-your-agent/).

**Other languages / existing OpenTelemetry setups:** the server speaks **OTLP/HTTP with JSON** at `POST /v1/traces` (gzip
supported, header `x-playback-key` if auth is on). It understands `gen_ai.*` and maps the Vercel AI SDK's `ai.*` and
OpenInference's `llm.*` attributes. **OTLP protobuf is not supported.** Fixture recording is a feature of this SDK only.

### 3. Create a dataset

Saving tests from the dashboard is enough for `playback-eval check`. To compare releases, keep the cases in a file,
`golden_dataset.json`:

```json
[
  {"id": "where-1", "input": "Where is my order TS-10001?", "expected": {"order_id": "TS-10001"}},
  {"id": "where-2", "input": "Has order TS-10002 shipped?", "expected": {"order_id": "TS-10002"}}
]
```

```bash
python -m playback.cli dataset push order-desk-golden golden_dataset.json
```

Datasets are **versioned**: changing a case's input or expected creates a new version.

### 4. Record fixtures

Save this as `eval_config.py`:

```python
from agent import handle
from playback.evals import no_errors, scorer


@scorer("mentions_order")
def mentions_order(ctx):                            # ctx: input, expected, output, error, spans, latency_ms, cost_usd...
    return ctx.expected["order_id"] in ctx.output


def config(ctx):
    return {
        "name": "order-desk",
        "dataset": "order-desk-golden",             # or "items": [...] for an inline dataset
        "agent": lambda message, run: handle(message),          # may be async def
        "scorers": [mentions_order, no_errors()],
        "trials": 1,                                # repeat cases for non-deterministic models; pass = >= half the trials
        "thresholds": {"mentions_order": 0.95},     # also --min mentions_order=0.95
    }
```

```bash
python -m playback.cli dataset record order-desk-golden eval_config.py
```

This runs every case **live once** and attaches the recording to it. Recording makes real calls, **including writes**,
so record against a **sandbox or staging** backend while it is healthy. Run it again to refresh the recordings.

### 5. Run experiments (replay)

```bash
python -m playback.cli run eval_config.py --label v1
# change your prompt, model or code, then:
python -m playback.cli run eval_config.py --label v2 --baseline v1 --fail-on-regression
```

The output gives each scorer's pass rate with a **95% Wilson interval**, then a paired comparison using **McNemar's
test**. The exit code is **1** if a gate fails, so it drops into CI. The server there must hold the recorded dataset:

```yaml
# .github/workflows/agent-evals.yml (one step)
- run: python -m playback.cli run eval_config.py --label ${{ github.sha }} --baseline v1 --fail-on-regression
  env:
    PLAYBACK_INGEST_URL: ${{ vars.PLAYBACK_INGEST_URL }}
    PLAYBACK_API_KEY: ${{ secrets.PLAYBACK_API_KEY }}
    LLM_PROVIDER: openai
    LLM_API_KEY: ${{ secrets.LLM_API_KEY }}
```

`run` flags: `--label`, `--baseline <label|exp_id>`, `--set k=v`, `--trials N`, `--live` (skip replay), `--strict-replay`
(error if an item has no recording), `--fail-on-regression`, `--min scorer=rate`, `--json`. Other commands:
`check`, `dataset push|record|list`, `compare <a> <b>`, `list`.

**Scorers** (`playback/evals/scorers.py`): `contains_expected`, `contains`, `not_contains`, `matches`, `valid_json`,
`max_latency`, `max_cost`, `no_errors`, `no_tool_errors`, `custom(name, fn)`, the `@scorer` decorator and
`llm_judge(rubric)`. A scorer returns `bool | float 0..1 | {"pass", "score", "reason"} | None` (None means
not applicable and is not counted). The context carries the run's **spans**, so you can grade the **trajectory**:
`ctx.http_calls()` lists every request the agent made (including attempted-but-unrecorded ones during replay) with
parsed bodies, `ctx.tool_calls()` lists every tool call with its arguments and result, and `ctx.attribute(key)` reads
span attributes. `llm_judge(rubric)` has a model grade each output; it
runs only when **`JUDGE_ENABLED=true`** in `.env`, and uses the `JUDGE_*` (default: `LLM_*`) model. See
[The LLM judge: on or off](#the-llm-judge-on-or-off).

### 6. Monitor and suggest

- **Monitors** run every 60 s, or via `POST /api/monitors/check`. Each compares an
  agent's most recent 20 runs with its earlier baseline: error rate, tool-error rate, **PSI drift** on latency and tokens
  (> 0.1 warning, > 0.25 critical), and slow outliers. It needs ≥ 15 production runs per agent, and experiment/replay
  traces are excluded. Alerts are de-duplicated per window, stored and printed to the server log.
- **Suggestions** draft a regression test from every failed or degraded run and flag flaky dependencies. **Nothing is
  applied until a human approves.** Approving adds the run (with its fixtures) to dataset `regressions`; then set its
  expected outcome.

### 7. Dashboard

`http://localhost:4318` has three pages. **Runs** lists what your agent did, with one row per step on each run. **Tests**
holds the runs you saved, each with rules such as "must happen" or "never". **Check my change** replays them against your
`@pb.agent` function and **Checks** says whether to ship. The same check runs as `playback-eval check` and exits 1 on
failure. Experiment comparisons, dataset editing and alerts have no screens; use the CLI and API. The dashboard is for one
person on one machine right now. See the [dashboard guide](https://docs.getplayback.dev/latest/guides/dashboard/).

---

## Replay: what you need to know

- **Tools are replayed, the model is not.** Calls to model hosts always go live.
- **A call that is not in the recording fails the case**, even if your agent catches the error. It never reaches the
  real service.
- **Non-HTTP tools must be marked** with `@pb.recorded_tool`, or they run for real.
- **Threads are covered, other processes are not** (`multiprocessing`, subprocesses, task queues).
- **Time is not replayed.** Take "now" from a tool response or inject a clock.
- **Recorded responses are stored as they are.** Secret headers and body keys are redacted, but protect the server and
  its `data/` folder.

Matching rules, limits and how to fix a miss: [Replay](https://github.com/grapine-ai/playback/blob/main/docs-site/concepts/replay.md).

---

## Configuration: the `.env` file

All settings live in **one `.env` file** in the project folder. Whatever the provider, the model is configured with the
**same four settings**:

```bash
cp .env.example .env               # PowerShell: Copy-Item .env.example .env
```

```ini
LLM_PROVIDER=openrouter            # which provider (list below); empty = the examples' offline model
LLM_URL=                           # API URL; leave empty for a built-in provider's default
LLM_API_KEY=sk-or-...              # that provider's key
LLM_MODEL=<a model id from openrouter.ai/models>
```

Switching provider means changing these lines: for example `LLM_PROVIDER=anthropic` and an Anthropic key.

**How it works**
- `LLM_PROVIDER` picks the provider, and with it the API type and the default URL. `LLM_URL`, `LLM_API_KEY` and
  `LLM_MODEL` apply to whichever provider is selected.
- An empty `LLM_PROVIDER` means no model: the examples use their offline rules model.
- **Real environment variables override `.env`**, so CI can inject secrets without a file. Empty values mean "not set".
- `.env` is **git-ignored**. Commit changes to `.env.example` instead.
- The CLI, the server, the walkthrough and the examples load `.env` from the current folder automatically. In your own
  code call **`pb.load_env()`** once at start-up (`PLAYBACK_ENV_FILE=<path>` points at another file).

**`LLM_PROVIDER` values** (for reference; also listed in `.env.example`)

| `LLM_PROVIDER` | API | URL used when `LLM_URL` is empty | `LLM_API_KEY` | `LLM_MODEL` when empty |
| --- | --- | --- | --- | --- |
| `anthropic` | Anthropic Messages (`anthropic` SDK) | SDK default (`https://api.anthropic.com`) | required | `claude-opus-5-5` |
| `openai` | OpenAI-compatible (`openai` SDK) | `https://api.openai.com/v1` | required | `gpt-6.2-astra` |
| `openrouter` | OpenAI-compatible | `https://openrouter.ai/api/v1` | required | must be set |
| `groq` | OpenAI-compatible | `https://api.groq.com/openai/v1` | required | must be set |
| `together` | OpenAI-compatible | `https://api.together.xyz/v1` | required | must be set |
| `mistral` | OpenAI-compatible | `https://api.mistral.ai/v1` | required | must be set |
| `deepseek` | OpenAI-compatible | `https://api.deepseek.com/v1` | required | must be set |
| `xai` | OpenAI-compatible | `https://api.x.ai/v1` | required | must be set |
| `gemini` | OpenAI-compatible | `https://generativelanguage.googleapis.com/v1beta/openai/` | required | must be set |
| `ollama` | OpenAI-compatible | `http://127.0.0.1:11434/v1` | not needed | must be set |
| any other name | OpenAI-compatible | **must be set** (Azure v1, vLLM, LiteLLM, a company gateway...) | if the endpoint needs one | must be set |
| `offline` / empty | the examples' built-in rules model, no calls | — | — | — |

```ini
# a company gateway or any other OpenAI-compatible endpoint: pick a name and set the URL
LLM_PROVIDER=gateway
LLM_URL=https://llm.mycompany.internal/v1
LLM_API_KEY=...
LLM_MODEL=...
```

The `LLM_URL` host is kept **live** (never recorded or replayed) automatically, including gateways and local servers.
In code, `playback.providers.resolve()` returns the resolved settings (`name`, `api`, `base_url`, `api_key`, `model`),
and `providers.complete(...)`, `providers.openai_client(...)` and `providers.anthropic_client(...)` use them. A missing
setting stops with one line naming it, for example `LLM_API_KEY is not set: add your openrouter key to .env`.

### The LLM judge: on or off

An **LLM judge** is a model that grades your agent's answers against a rubric. It is the `llm_judge(...)` scorer in an
eval config; the refund-desk example has one, `reply_quality`. **Whether judges run is one setting:**

```ini
JUDGE_ENABLED=false        # true = llm_judge scorers run (and cost model calls); false = they are skipped entirely
```

When it is off, judge scorers are left out of the experiment: no calls are made and nothing is gated on them. The run
prints `(scorer reply_quality skipped: JUDGE_ENABLED is off)`. When it is on, the judge uses the **same model as the
agent** unless you give it its own, with the same four settings under a `JUDGE_` prefix:

```ini
JUDGE_ENABLED=true
JUDGE_PROVIDER=anthropic   # optional: empty = same as LLM_PROVIDER
JUDGE_API_KEY=sk-ant-...   # empty = LLM_API_KEY (only when it is the same provider)
JUDGE_MODEL=               # empty = LLM_MODEL / the provider's default
JUDGE_URL=                 # empty = LLM_URL / the provider's default
```

A common setup is a cheap agent model with a stronger judge, or even the offline agent with a real judge. If
`JUDGE_ENABLED=true` but no judge model is configured, the run stops before any item runs, with a message naming what to
set. In code, `llm_judge(..., enabled=True)` forces a judge on regardless of the setting.

Prices for Anthropic and OpenAI models are built in; add others with `PLAYBACK_PRICING` (see
the settings list in `.env.example`). Every setting is documented in
[`.env.example`](https://github.com/grapine-ai/playback/blob/main/.env.example).

**What's tested:** `.env` parsing and precedence, the settings and judge rules and their error messages, the judge
switch (no judge calls when off), and the full OpenAI-compatible path: the real `openai` SDK against a local compatible
server configured purely through `LLM_*` / `JUDGE_*`. Calls to the hosted Anthropic, OpenAI and OpenRouter services are
not tested here, because they need live keys.

---

## Server API (all JSON; add `x-playback-key` if auth is on)

| Method & path | Purpose |
| --- | --- |
| `POST /v1/traces` | OTLP/JSON ingest |
| `GET /api/traces?q&status&agent&experiment=exclude\|include\|only&limit&offset&sort&order&from&to` | list runs (summaries), sortable and time-bounded |
| `GET /api/traces/:id` · `/fixtures` | spans + summary · recorded HTTP fixtures and tool results (`toolFixtures`) in call order |
| `GET /api/stats` | health tiles |
| `GET /api/overview?range=24h\|7d\|30d\|all` | overview: stats, series, latest comparison verdict, open alerts and latest trace time |
| `GET /api/pulse?since=<ms>` | new production traces and alerts since a millisecond timestamp |
| `GET /api/datasets` · `GET/PUT /api/datasets/:name[?version]` | list · read / replace (versioned) |
| `POST /api/datasets/:name/items` · `/from-trace` | upsert items · add a trace as an item |
| `DELETE /api/datasets/:name/items/:id` | remove a dataset item as a new version |
| `POST /api/experiments` · `GET /api/experiments[?name&label&datasetName&full]` · `GET /api/experiments/:id` | record / list / read |
| `GET /api/compare?a=&b=` | McNemar comparison of two experiments plus its verdict |
| `GET /api/alerts` · `POST /api/monitors/check` | alerts · run monitors now |
| `GET /api/agents` · `POST /api/agents/:name/reset` · `POST /api/agents/:name/remove` | registered agents · start an example agent over · delete an example agent's data |
| `GET /api/tests` | every saved test across datasets |
| `POST /api/jobs` · `GET /api/jobs/:id` | run a check or experiment on this machine |
| `GET /api/suggestions` · `POST /api/suggestions/:id/approve\|dismiss` | drafted tests |

---

## What is not included

Playback is a library plus a single-node server. It does not include: OTLP protobuf ingest (JSON only), a transparent
proxy for non-Python agents (capture is in-process, Python only), online evals, annotation queues, multi-tenant
projects, SSO or retention policies. The server keeps JSON-file persistence, which is fine for tens of thousands of
spans; implement the `Store` interface on a real database beyond that.

---

## Tests

```bash
python -m unittest discover -s tests -t .      # offline (pytest works too)
```

The suite is self-contained and needs no network or API keys:

- **statistics** against known values (Wilson, exact McNemar, chi-square branch, PSI) and pairing rules;
- **fixtures**: key normalisation, redaction, replay queues and misses;
- **recorded tools**: a SQLite tool replayed with the database file deleted, recorded errors re-raised, misses and
  passthrough, `strict_tools`, `tools="off"`, async tools;
- **end to end** in-process (SDK, server, API): record and replay through urllib, requests, httpx, urllib3 and aiohttp
  with the upstream hit-counter unchanged, replay misses, live-host bypass, experiments with regression detection,
  dataset versioning, suggestion approval, auth, gzip and stock-OTLP ingest;
- **`.env` and providers**: file syntax, precedence, auto-selection order, custom providers and error messages;
- **pricing**: building price tables without global state.

The refund-desk and order-status scenarios are tested in the examples repository. Calls to the hosted Anthropic, OpenAI
and OpenRouter services are not tested because they need live API keys.

## Documentation and support

- [Documentation](https://docs.getplayback.dev): getting started, guides, CLI and API reference.
- [Troubleshooting](https://docs.getplayback.dev/latest/guides/troubleshooting/)
- [Report a bug or ask for a feature](https://github.com/grapine-ai/playback/issues)

## Contributing and security

See [CONTRIBUTING.md](https://github.com/grapine-ai/playback/blob/main/CONTRIBUTING.md). Do not open a public issue for a security problem: email
security@grapine.ai (see [SECURITY.md](https://github.com/grapine-ai/playback/blob/main/SECURITY.md)).

## License

[Apache-2.0](https://github.com/grapine-ai/playback/blob/main/LICENSE). See [NOTICE](https://github.com/grapine-ai/playback/blob/main/NOTICE). Copyright [Grapine Intelligence](https://www.grapine.ai).
