"""playback (Python): tracing, HTTP record/replay, experiments and monitoring for LLM agents.

Typical agent-side use:

    import playback as pb

    pb.init(service_name="refund-desk")          # PLAYBACK_INGEST_URL, default http://localhost:4318
    with pb.span("refund-desk.handle", {**pb.run_attributes(agent="refund-desk", user=customer_id),
                                         "playback.input": message}) as root:
        with pb.llm(provider="anthropic", model=MODEL, messages=msgs) as call:
            ...; call.record(text, input_tokens=..., output_tokens=...)
        with pb.tool("get_order", {"order_id": oid}) as t:
            order = t.result(fetch_order(oid))   # HTTP via urllib/requests/httpx/urllib3/aiohttp is recorded
        root.set_attribute("playback.output", reply)

Tools that don't use HTTP (databases, MCP over stdio, files, other SDKs) are recorded and replayed at the tool level:

    @pb.recorded_tool("get_customer")
    def get_customer(customer_id): ...           # in replay the recorded result is returned; the function does not run
"""
from . import agents
from .agents import agent
from .env import load_env
from .fixtures import (
    DEFAULT_SKIP_HOSTS,
    Replay,
    ReplayMiss,
    add_live_hosts,
    fixture_key,
    fixtures_from_spans,
    live_hosts,
    set_skip_hosts,
    tool_fixtures_from_spans,
    tool_key,
)
from .tools import ReplayedToolError, arun_tool, recorded_tool, run_tool
from .tracing import (
    ATTR_KEYS,
    LLMCall,
    RunResult,
    Span,
    ToolCall,
    active_span,
    capture_run,
    current_trace_id,
    flush,
    init,
    llm,
    replaying,
    run_attributes,
    set_default_run_attributes,
    shutdown,
    span,
    tool,
    traced,
)

__version__ = "0.2.0"

__all__ = [
    "ATTR_KEYS", "DEFAULT_SKIP_HOSTS", "LLMCall", "Replay", "ReplayMiss", "ReplayedToolError", "RunResult", "Span",
    "ToolCall", "active_span", "add_live_hosts", "agent", "arun_tool", "capture_run", "current_trace_id", "fixture_key",
    "fixtures_from_spans", "flush", "init", "live_hosts", "llm", "load_env", "recorded_tool",
    "replaying", "run_attributes", "run_tool", "set_default_run_attributes", "set_skip_hosts", "shutdown", "span",
    "tool", "tool_fixtures_from_spans", "tool_key", "traced",
]
