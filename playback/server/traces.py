"""Build one summary row from raw trace spans."""
from __future__ import annotations

from ..pricing import cost_usd


def normalize_span(span: dict) -> dict:
    """Map known vendor fields to canonical attributes for shared server queries.

    Args:
        span: Raw span mapping to normalize in place.

    Returns:
        The same span with recognized attributes added.
    """
    a = span["attributes"]

    def put(key, value):
        if a.get(key) is None and value is not None:
            a[key] = value

    # Vercel AI SDK `ai.*`
    put("gen_ai.request.model", a.get("ai.model.id"))
    put("gen_ai.provider.name", a.get("ai.model.provider"))
    put("gen_ai.usage.input_tokens", a.get("ai.usage.inputTokens", a.get("ai.usage.promptTokens")))
    put("gen_ai.usage.output_tokens", a.get("ai.usage.outputTokens", a.get("ai.usage.completionTokens")))
    put("gen_ai.agent.name", a.get("ai.telemetry.functionId"))
    # OpenInference
    put("gen_ai.request.model", a.get("llm.model_name"))
    put("gen_ai.usage.input_tokens", a.get("llm.token_count.prompt"))
    put("gen_ai.usage.output_tokens", a.get("llm.token_count.completion"))
    put("service.name", (span.get("resource") or {}).get("service.name"))
    return span


def _first(spans: list[dict], key: str):
    for s in spans:
        if s["attributes"].get(key) is not None:
            return s["attributes"][key]
    return None


def is_http(s: dict) -> bool:
    """Identify spans with HTTP attributes for call and error summaries.

    Args:
        s: Span mapping to inspect.

    Returns:
        True when the span contains an HTTP method attribute.
    """
    return "http.request.method" in s["attributes"]


def is_tool(s: dict) -> bool:
    """Identify tool spans for tool-call and error summaries.

    Args:
        s: Span mapping to inspect.

    Returns:
        True when the span names a generative AI tool.
    """
    return "gen_ai.tool.name" in s["attributes"]


def is_llm(s: dict) -> bool:
    """Identify model spans so token and cost totals exclude other work.

    Args:
        s: Span mapping to inspect.

    Returns:
        True when the span contains model usage or a chat operation.
    """
    a = s["attributes"]
    return "gen_ai.usage.input_tokens" in a or a.get("gen_ai.operation.name") == "chat"


def _str(v):
    return None if v is None else str(v)


def _clip(v, n=300):
    return v[:n] + "..." if v and len(v) > n else v


def summarize(trace_id: str, raw_spans: list[dict]) -> dict:
    """Aggregate spans into the row consumed by dashboards and monitor rules.

    Args:
        trace_id: Identifier shared by all spans in the trace.
        raw_spans: Raw spans belonging to the trace.

    Returns:
        A compact trace summary with timing, status, usage, and attributes.
    """
    spans = sorted(raw_spans, key=lambda s: s["startMs"])
    ids = {s["spanId"] for s in spans}
    root = next((s for s in spans if not s.get("parentSpanId") or s["parentSpanId"] not in ids), spans[0])
    ordered = [root] + [s for s in spans if s is not root]
    start = min(s["startMs"] for s in spans)
    end = max(s["endMs"] for s in spans)

    input_tokens = output_tokens = 0
    total_cost, unknown_pricing, llm_calls = 0.0, False, 0
    models: list[str] = []
    for s in filter(is_llm, spans):
        a = s["attributes"]
        model = a.get("gen_ai.response.model") or a.get("gen_ai.request.model")
        i, o = a.get("gen_ai.usage.input_tokens") or 0, a.get("gen_ai.usage.output_tokens") or 0
        input_tokens += i
        output_tokens += o
        llm_calls += 1
        if model and model not in models:
            models.append(model)
        if a.get("playback.cost_usd") is not None:
            usd, known = float(a["playback.cost_usd"]), True
        else:
            usd, known = cost_usd(model, i, o)
        total_cost += usd
        if not known and (i or o):
            unknown_pricing = True

    error_spans = [s for s in spans if s["status"]["code"] == "error"]
    return {
        "traceId": trace_id,
        "name": root["name"],
        "service": (root.get("resource") or {}).get("service.name") or _first(ordered, "service.name"),
        "startMs": start, "endMs": end, "durationMs": end - start,
        "spanCount": len(spans),
        "status": "error" if root["status"]["code"] == "error" else "degraded" if error_spans else "ok",
        "errors": len(error_spans),
        "toolErrors": sum(1 for s in error_spans if is_tool(s) or is_http(s)),
        "errorMessage": (error_spans[0]["status"].get("message") or None) if error_spans else None,
        "llmCalls": llm_calls,
        "httpCalls": sum(1 for s in spans if is_http(s)),
        "toolCalls": sum(1 for s in spans if is_tool(s)),
        "fixtures": sum(1 for s in spans if s["attributes"].get("playback.fixture")
                        or s["attributes"].get("playback.tool_fixture")),
        "toolFixtures": sum(1 for s in spans if s["attributes"].get("playback.tool_fixture")),
        "replayed": any(s["attributes"].get("playback.replayed") for s in spans),
        "inputTokens": input_tokens, "outputTokens": output_tokens,
        "costUsd": total_cost, "unknownPricing": unknown_pricing,
        "models": models,
        "agent": _str(_first(ordered, "gen_ai.agent.name")),
        "session": _str(_first(ordered, "session.id")),
        "user": _str(_first(ordered, "user.id")),
        "version": _str(_first(ordered, "service.version")),
        "environment": _str(_first(ordered, "deployment.environment.name")),
        "tags": _first(ordered, "langfuse.tags"),
        "input": _clip(_str(root["attributes"].get("playback.input"))),
        "output": _clip(_str(root["attributes"].get("playback.output"))),
        "experiment": _str(root["attributes"].get("playback.experiment")),
    }
