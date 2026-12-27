---
title: Instrument your agent
---

# Instrument your agent

This guide shows how to instrument a complete agent with Playback spans, model calls, tool calls and run metadata. For the shortest set of changes to an existing agent, start with [Add Playback to your agent](add-to-your-agent.md).

## Start tracing

Call `pb.init()` once at start-up and `pb.shutdown()` when the process ends:

```text
pb.init(endpoint=None, *, api_key=None, service_name=None, headers=None, flush_interval=1.0,
        capture_http=True, record_fixtures=True, max_fixture_bytes=262144, skip_hosts=None)
```

`pb.init()` resolves its settings from the arguments first, then the environment:

- `endpoint` falls back to `PLAYBACK_INGEST_URL`, default `http://localhost:4318`. A trailing `/v1/traces` suffix is stripped and the exporter posts to `<base>/v1/traces`.
- `api_key` falls back to `PLAYBACK_API_KEY`, default `pb_dev`.
- `service_name` falls back to `PLAYBACK_SERVICE_NAME`, then `OTEL_SERVICE_NAME`, then `agent`.

Calling `init()` twice is a no-op until `shutdown()` has reset the configuration. When `capture_http` is true, `init()` installs the HTTP capture adapters; `skip_hosts` replaces the host list excluded from recording. The exporter batches finished spans every `flush_interval` seconds or at 100 spans. Call `pb.flush()` to send queued spans now, and `pb.shutdown()` to flush, stop the exporter and remove HTTP capture.

Without `init()`, spans are still created so local evaluations can collect them, but nothing is exported. Tracing never raises into agent code. If an export is answered 429/5xx or cannot connect, the same batch is retried with backoff for up to five minutes (honoring the server's `Retry-After`) before it is dropped. The queue holds at most 2,048 spans; when full during an outage, the oldest queued spans are dropped. Export errors are printed to stderr only when `PLAYBACK_LOG_LEVEL` is set.

You can call `pb.load_env()` once before `init()` to read a `.env` file; the CLI and server do this automatically. See [Configuration](../reference/configuration.md).

## Mark your agent's entry point

```python
import playback as pb

pb.init(service_name="my-agent")


@pb.agent
def handle(message):
    return "done"
```

`@pb.agent` traces each call, stores the input and output, and registers the function on this machine so the dashboard and `playback-eval check` can run it. Use it on a top-level function that takes one input. Pass `trace=False` if the function already opens its own root span. See [Local dashboard](dashboard.md#registering-an-agent).

## Spans and metadata

`pb.span(name, attributes=None, *, kind="internal", root=False, trace_id=None)` is a context manager that makes the span active for its block. It is a child of the active span unless `root=True`, in which case it starts a new trace. The active span lives in a `ContextVar`, so it follows function calls and `await`s and each worker thread or asyncio task keeps its own. Exceptions are recorded on the span with status `error` and re-raised; the span always ends, and a normal exit sets status `ok` if it is still unset.

`Span` provides `set_attribute`, `set_attributes`, `add_event`, `record_exception`, `set_status`, `to_dict` and the `traceparent` property. `pb.active_span()` returns the active span and `pb.current_trace_id()` returns its trace ID.

`pb.run_attributes(...)` maps identity and deployment metadata to canonical attribute names from `ATTR_KEYS`:

| Argument | Attribute |
|---|---|
| `session` | `session.id` |
| `conversation` | `gen_ai.conversation.id` |
| `user` | `user.id` |
| `agent` | `gen_ai.agent.name` |
| `environment` | `deployment.environment.name` |
| `version` | `service.version` |
| `release` | `langfuse.release` |
| `tags` | `langfuse.tags` |
| `metadata` | `gen_ai.metadata` |

`pb.set_default_run_attributes(...)` stores defaults that `run_attributes()` applies when an argument is not given explicitly. Store the user input on the root span as `playback.input` for datasets and replay, and the answer as `playback.output` for the dashboard.

## Model calls

`pb.llm(*, provider="unknown", model="unknown", messages=None, system=None, temperature=None, max_tokens=None, agent=None, record_inputs=True, record_outputs=True)` opens a client span named `chat <model>` and yields an `LLMCall`. Call `call.record(text=None, *, input_tokens=None, output_tokens=None, model=None, cost_usd=None)` with the response. It writes the `gen_ai.*` attributes (`gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`, request settings and usage counts), records inputs under `gen_ai.input.messages` and outputs under `gen_ai.output.messages` when enabled, and stores an explicit `playback.cost_usd` when given. Model calls stay live; they are never recorded or replayed.

## Tool calls

`pb.tool(name, arguments=None)` opens a `tool <name>` span and yields a `ToolCall`; call `result(value)` to record the result and return it. The span carries `gen_ai.operation.name="execute_tool"`, `gen_ai.tool.name`, `gen_ai.tool.call.arguments` and `gen_ai.tool.call.result`. `pb.tool` traces a call but cannot skip its own body, so it cannot replay a tool. For recorded and replayable tools use `@pb.recorded_tool`, `pb.run_tool` or `pb.arun_tool` as described in [Recording and fixtures](../concepts/recording.md).

## Decorator and capture_run

`@pb.traced(name=None, **attributes)` wraps a sync or async function in a span whose name defaults to `fn.__qualname__` and whose attributes are the keyword arguments.

`pb.capture_run(name, attributes, fn)` runs `fn(span)` in a root span and returns `RunResult(value, error, trace_id, spans, latency_ms)`. If `fn` returns an awaitable, `capture_run` awaits it on a private event loop. Exceptions from `fn` are stored in `error` instead of being raised, so callers can inspect the trace of a failed run. Experiments use `capture_run` for each trial.

## Complete agent

This offline example uses only the standard library and `playback`. It starts and stops tracing inside the handler to stay self-contained; do not do that in a function marked with `@pb.agent`. Replace `scripted_model` with a call through `playback.providers` or your own provider client when you connect a model.

```python
import playback as pb

ORDERS = {"TS-10007": {"status": "shipped"}}


def scripted_model(prompt):
    # Replace this rule with a real provider call when you connect a model.
    return "Order TS-10007 is shipped."


@pb.traced("orders.lookup")
def lookup_order(order_id):
    return ORDERS.get(order_id, {"status": "unknown"})


def handle_message(message):
    pb.init(service_name="instrument-example")
    try:
        with pb.span("agent.handle", {**pb.run_attributes(agent="order-desk", environment="local"),
                                      "playback.input": message}) as root:
            with pb.llm(provider="offline", model="offline-rules",
                        messages=[{"role": "user", "content": message}]) as call:
                reply = scripted_model(message)
                call.record(reply, input_tokens=0, output_tokens=0)
            with pb.tool("lookup_order", {"order_id": "TS-10007"}) as tool_call:
                order = tool_call.result(lookup_order("TS-10007"))
            answer = f"Order TS-10007 is {order['status']}."
            root.set_attribute("playback.output", answer)
            return answer
    finally:
        pb.shutdown()


if __name__ == "__main__":
    print(handle_message("Where is order TS-10007?"))
```
