---
title: Add Playback to your agent
---

# Add Playback to your agent

This page shows what to add to an existing agent so you can record its runs, save them as tests and check a change before you ship it. It uses a small order-status agent.

## Before

The agent looks up an order over HTTP, reads the customer from a database, and asks a model for the reply. `scripted_model` stands in for your model client, and `find_customer` for your database query.

```python
import json
import os
import urllib.request

ORDERS_URL = os.environ.get("ORDERS_URL", "http://127.0.0.1:4100")


def find_customer(customer_id):
    return {"name": "Asha", "tier": "gold"}  # your database query


def get_order(order_id):
    with urllib.request.urlopen(f"{ORDERS_URL}/orders/{order_id}") as response:
        return json.load(response)


def scripted_model(prompt):
    return "Your order has shipped."  # your model call


def handle(message):
    order = get_order("TS-10007")
    customer = find_customer("C-17")
    return scripted_model(f"{message} {order} {customer}")


if __name__ == "__main__":
    print(handle("Where is order TS-10007?"))
```

## After

```python
import json
import os
import urllib.request

import playback as pb

ORDERS_URL = os.environ.get("ORDERS_URL", "http://127.0.0.1:4100")


@pb.recorded_tool("find_customer")  # 3. a tool that does not use HTTP
def find_customer(customer_id):
    return {"name": "Asha", "tier": "gold"}  # your database query


def get_order(order_id):  # HTTP: nothing to add
    with urllib.request.urlopen(f"{ORDERS_URL}/orders/{order_id}") as response:
        return json.load(response)


def scripted_model(prompt):
    return "Your order has shipped."  # your model call


@pb.agent(name="order-desk")  # 2. the entry point
def handle(message):
    order = get_order("TS-10007")
    customer = find_customer("C-17")
    prompt = f"{message} {order} {customer}"
    with pb.llm(provider="offline", model="scripted", messages=[{"role": "user", "content": prompt}]) as call:  # 4
        reply = scripted_model(prompt)
        call.record(reply)
    return reply


if __name__ == "__main__":
    pb.init(service_name="order-desk")  # 1. once, at start-up
    try:
        print(handle("Where is order TS-10007?"))
    finally:
        pb.shutdown()  # sends what is still queued
```

## What you add

| # | Add | Needed? | Without it |
|---|---|---|---|
| 1 | `pb.init(service_name=...)` once, when your process starts | Yes | Nothing is sent to the server, and HTTP calls are not captured. |
| 2 | `@pb.agent` on the function that takes one input and runs the agent | Yes, for **Check my change** | The dashboard and `playback-eval check` cannot run your agent. |
| 3 | `@pb.recorded_tool` on each tool that does not use HTTP (database, MCP over stdio, files, gRPC) | Yes, for each such tool | The tool **runs for real** during a check. |
| 4 | `pb.llm(...)` around each model call | Recommended | The model call is not listed as a step of the run. |

HTTP calls made with `urllib`, `requests`, `httpx`, `httpx2`, `urllib3` or `aiohttp` need no change. To give one a readable name in the dashboard, wrap it in [`pb.tool`](instrument-your-agent.md#tool-calls). Choose the name before you save tests, because a test's rules refer to steps by name.

## Run it

1. Start the server with `playback-server`.
2. Run your agent once. The run appears under **Runs** at `http://localhost:4318`.
3. Open the run and press **Save as test**.
4. Change your agent, then press **Check my change**, or run `playback-eval check`.

A check calls your function again with the saved input. HTTP calls and recorded tools are answered from the recording. **Model calls are live**, so a check needs your model key, costs what those calls cost and can give a different reply each time.

To use another port, see [Use another port](dashboard.md#use-another-port).

## Before you rely on a check

### Threads are covered, processes are not

Calls made in `threading.Thread`, `ThreadPoolExecutor`, `asyncio` tasks and `asyncio.to_thread` belong to the run, and are recorded and replayed with nothing to add. This starts when `pb.init()` is called.

!!! danger "Other processes reach the real backend"
    `multiprocessing`, `ProcessPoolExecutor`, subprocesses and task queues run outside your process. Their calls are not recorded, and during a check they go to the real service. Make the hand-off a [recorded tool](../concepts/recording.md#recording-non-http-tools).

### A call that is not in the recording fails the test

The call raises `pb.ReplayMiss`. If your code catches it, for example with `except Exception` around a tool, the test still fails and names the call. This also covers a call that failed with no response while recording, and a response larger than `max_fixture_bytes`, because neither was recorded.

### Everything else runs for real

Writes through a database driver, emails, files and subprocesses happen during a check unless they are recorded tools. Point checks at a test environment. A recorded tool that has no recording at all in a test also runs; see [Recording and fixtures](../concepts/recording.md).

## The entry point

- Decorate a **top-level** function. A method or a nested function is traced but not registered.
- It takes **one input**. Use a string. A check passes the saved input back as text, so a function that was first called with a dictionary receives a JSON string.
- The function is registered when it is **first called**, not when the module is imported. Run your agent once, or call `pb.agents.register(handle)`.
- The registry holds one entry per name for your user account. Two projects that both use the name `handle` overwrite each other, so set `name=`.
- If you move or rename the file or function, run the agent once again.
- A check imports your module. Keep start-up code that has side effects under `if __name__ == "__main__":`.
- Do not call `pb.init()` or `pb.shutdown()` inside the function.
- Pass `trace=False` only if the function opens its own root span.
- Keep service addresses the same between recording and checking. A call is matched by its full URL.
- A check does not see variables you set only in the shell where you ran the agent. Put them in `.env` in the folder you run from, or in `versions`.

To offer a choice of settings when checking, declare versions. Each one is a set of environment variables, applied before your module is imported:

```python
@pb.agent(name="order-desk", versions={"new-prompt": {"PROMPT_VERSION": "2"}})
def handle(message):
    return "done"
```

## Next steps

- [Local dashboard](dashboard.md): saving tests and reading checks.
- [Instrument your agent](instrument-your-agent.md): spans, run metadata and the tracing API.
- [Gate a pull request in CI](ci-gating.md).
