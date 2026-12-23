"""Scorers.

A scorer is `Scorer(name, fn)` where `fn(ctx: ScoreContext)` returns one of:
    bool                      pass / fail
    float in 0..1             score; passes at >= 0.5
    dict {pass, score?, reason?}
    None                      not applicable to this item (not counted)

Because the context carries the run's *spans*, a scorer can grade the trajectory (which tools were called, with what
arguments, what HTTP requests were made), not just the final text. See ScoreContext.http_calls() and .attribute().
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any
from collections.abc import Callable


def text_of(o: Any) -> str:
    """Convert a common agent output value to the text scorers should inspect.

    Args:
        o: Agent output, often a string, mapping, or response object.

    Returns:
        Text extracted from the value, or a string representation.

    Example:
        ```python
        from playback.evals import text_of

        assert text_of({"answer": "ready"}) == "ready"
        ```
    """
    if isinstance(o, str):
        return o
    if o is None:
        return ""
    if isinstance(o, dict):
        for k in ("text", "reply", "answer", "output"):
            if isinstance(o.get(k), str):
                return o[k]
    for k in ("text", "reply", "answer", "output"):
        v = getattr(o, k, None)
        if isinstance(v, str):
            return v
    return json.dumps(o, default=str)


@dataclass
class ScoreContext:
    """Input, output, trace, and metrics supplied to a scorer.

    Example:
        ```python
        from playback.evals import ScoreContext

        context = ScoreContext(input="question", expected="answer", output="answer",
                               error=None, latency_ms=12.0)
        ```
    """
    input: Any
    expected: Any
    output: Any
    error: BaseException | None
    latency_ms: float
    spans: list[dict] = field(default_factory=list)
    trace_id: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    tool_errors: int = 0

    @property
    def text(self) -> str:
        """Return the output in text form for text-based scorers.

        Returns:
            Text extracted from the output value.
        """
        return text_of(self.output)

    def attribute(self, key: str, default: Any = None) -> Any:
        """Find the first matching attribute in root-first span order.

        Args:
            key: Span attribute name to find.
            default: Value returned when no span contains the attribute.

        Returns:
            The first matching attribute value or ``default``.
        """
        for s in sorted(self.spans, key=lambda s: (s.get("parentSpanId") is not None, s["startMs"])):
            if key in s["attributes"]:
                return s["attributes"][key]
        return default

    def http_calls(self) -> list[dict]:
        """Return HTTP calls made by the agent in trace order.

        Calls include recorded, replayed, and replay-missed requests. Request
        and response bodies are decoded as JSON when possible.

        Returns:
            Dictionaries with method, URL, bodies, status, replayed, and missed fields.
        """
        out = []
        for s in sorted(self.spans, key=lambda s: s["startMs"]):
            a = s["attributes"]
            if "http.request.method" not in a:
                continue
            call = {"method": a["http.request.method"], "url": a.get("url.full"), "request_body": None,
                    "status": a.get("http.response.status_code"), "response_body": None,
                    "replayed": bool(a.get("playback.replayed")), "missed": "playback.replay_miss" in a}
            raw = a.get("playback.fixture") or a.get("playback.replay_miss")
            if raw:
                f = json.loads(raw)
                req_body = (f.get("request") or {}).get("body", f.get("body"))
                call["request_body"] = _maybe_json(req_body)
                if f.get("response"):
                    call["response_body"] = _maybe_json(f["response"].get("body"))
            out.append(call)
        return out

    def tool_results(self) -> list[str]:
        """Return recorded tool result strings found on the trace spans.

        Returns:
            Tool result values in span order.
        """
        return [s["attributes"]["gen_ai.tool.call.result"] for s in self.spans if "gen_ai.tool.call.result" in s["attributes"]]

    def tool_calls(self) -> list[dict]:
        """Return traced tool calls in chronological order.

        The result includes calls made through ``pb.tool``, ``pb.recorded_tool``,
        ``run_tool``, and ``arun_tool``, including replay misses.

        Returns:
            Dictionaries with name, arguments, result, error, recorded, replayed,
            and missed fields.
        """
        out = []
        for s in sorted(self.spans, key=lambda s: s["startMs"]):
            a = s["attributes"]
            if "gen_ai.tool.name" not in a:
                continue
            fx = _maybe_json(a.get("playback.tool_fixture")) or {}
            miss = _maybe_json(a.get("playback.tool_replay_miss")) or {}
            result = fx.get("result") if "result" in fx else _maybe_json(a.get("gen_ai.tool.call.result"))
            err = (fx.get("error") or {}).get("message") if fx.get("error") else (
                s["status"].get("message") if s.get("status", {}).get("code") == "error" else None)
            out.append({"name": a["gen_ai.tool.name"],
                        "arguments": _maybe_json(a.get("gen_ai.tool.call.arguments")) if "arguments" not in miss else miss["arguments"],
                        "result": result, "error": err, "recorded": bool(fx), "replayed": bool(a.get("playback.replayed")),
                        "missed": bool(miss)})
        return out


def _maybe_json(v: Any) -> Any:
    if isinstance(v, str) and v:
        try:
            return json.loads(v)
        except ValueError:
            return v
    return v


@dataclass
class Scorer:
    """Pair a scorer name with its callable and enabled state.

    Example:
        ```python
        from playback.evals import Scorer

        pass_all = Scorer("pass_all", lambda context: True)
        ```
    """
    name: str
    fn: Callable[[ScoreContext], Any]
    enabled: bool = True          # disabled scorers are left out of the experiment (e.g. llm_judge with JUDGE_ENABLED off)
    disabled_reason: str = ""

    def __call__(self, ctx: ScoreContext) -> Any:
        """Evaluate one item by calling the wrapped scorer function.

        Args:
            ctx: Item, result, trace, and metrics to evaluate.

        Returns:
            The scorer's boolean, numeric, mapping, or not-applicable result.
        """
        return self.fn(ctx)


def normalize_result(r: Any) -> dict | None:
    """Normalize supported scorer results to a pass and score mapping.

    Args:
        r: Boolean, numeric score, result mapping, or ``None``.

    Returns:
        A normalized result mapping, or ``None`` when the scorer does not apply.

    Example:
        ```python
        from playback.evals import normalize_result

        assert normalize_result(True)["pass"]
        ```
    """
    if r is None:
        return None
    if isinstance(r, bool):
        return {"pass": r, "score": 1.0 if r else 0.0}
    if isinstance(r, (int, float)):
        return {"pass": r >= 0.5, "score": float(r)}
    passed = bool(r.get("pass"))
    return {"pass": passed, "score": r.get("score", 1.0 if passed else 0.0), "reason": r.get("reason")}


def custom(name: str, fn: Callable[[ScoreContext], Any]) -> Scorer:
    """Register a callable that inspects an evaluation's ``ScoreContext``.

    Args:
        name: Name used in reports and thresholds.
        fn: Function that evaluates a ``ScoreContext``.

    Returns:
        A configured scorer.

    Example:
        ```python
        from playback.evals import custom

        nonempty = custom("nonempty", lambda context: bool(context.text))
        context = ScoreContext("question", None, "answer", None, 12.0)
        assert nonempty(context) is True
        ```
    """
    return Scorer(name, fn)


def scorer(name: str | None = None):
    """Decorate a context function so an evaluation can use it as a scorer.

    Args:
        name: Optional report name; defaults to the decorated function name.

    Returns:
        A decorator that returns a ``Scorer`` instance.

    Example:
        ```python
        from playback.evals import scorer

        @scorer("has_text")
        def has_text(context):
            return bool(context.text)

        sample = ScoreContext("question", None, "answer", None, 12.0)
        assert has_text(sample) is True
        ```
    """
    def deco(fn):
        return Scorer(name or fn.__name__, fn)
    return deco


def contains_expected(name: str = "contains_expected") -> Scorer:
    """Case-insensitively check that output includes every expected string.

    Args:
        name: Name used in reports and thresholds.

    Returns:
        A scorer that is not applicable when no expected value is set.

    Example:
        ```python
        from playback.evals import contains_expected

        expected_text = contains_expected()
        context = ScoreContext("question", "answer", "The answer is ANSWER.", None, 12.0)
        assert expected_text(context)["pass"] is True
        ```
    """
    def fn(ctx: ScoreContext):
        if ctx.expected is None:
            return None
        wants = ctx.expected if isinstance(ctx.expected, list) else [ctx.expected]
        text = ctx.text.lower()
        missing = [str(w) for w in wants if str(w).lower() not in text]
        return {"pass": not missing, "reason": f"missing: {', '.join(missing)}" if missing else None}
    return Scorer(name, fn)


def contains(s: str, name: str | None = None) -> Scorer:
    """Create a case-sensitive substring check over the agent's text output.

    Args:
        s: Case-sensitive substring to find.
        name: Optional report name.

    Returns:
        A substring scorer.

    Example:
        ```python
        from playback.evals import contains

        mentions_order = contains("order")
        context = ScoreContext("question", None, "Your order is ready.", None, 12.0)
        assert mentions_order(context) is True
        ```
    """
    return Scorer(name or f"contains({s})", lambda ctx: s in ctx.text)


def not_contains(s: str, name: str | None = None) -> Scorer:
    """Create a case-sensitive check that rejects output containing a substring.

    Args:
        s: Case-sensitive substring to reject.
        name: Optional report name.

    Returns:
        A negative substring scorer.

    Example:
        ```python
        from playback.evals import not_contains

        avoids_secrets = not_contains("password")
        context = ScoreContext("question", None, "Your order is ready.", None, 12.0)
        assert avoids_secrets(context) is True
        ```
    """
    return Scorer(name or f"not_contains({s})", lambda ctx: s not in ctx.text)


def matches(pattern: str, name: str | None = None) -> Scorer:
    """Create a check that searches output text for a regular expression.

    Args:
        pattern: Regular expression searched within output text.
        name: Optional report name.

    Returns:
        A regular expression scorer.

    Example:
        ```python
        from playback.evals import matches

        has_ticket_id = matches(r"TS-\\d+")
        context = ScoreContext("question", None, "Ticket TS-123 is ready.", None, 12.0)
        assert has_ticket_id(context) is True
        ```
    """
    rx = re.compile(pattern)
    return Scorer(name or f"matches({pattern})", lambda ctx: bool(rx.search(ctx.text)))


def valid_json(name: str = "valid_json") -> Scorer:
    """Create a check that parses the output text as JSON.

    Args:
        name: Name used in reports and thresholds.

    Returns:
        A JSON validity scorer.

    Example:
        ```python
        from playback.evals import valid_json

        parses = valid_json()
        context = ScoreContext("question", None, '{"ok": true}', None, 12.0)
        assert parses(context) is True
        ```
    """
    def fn(ctx):
        try:
            json.loads(ctx.text)
            return True
        except ValueError:
            return False
    return Scorer(name, fn)


def max_latency(ms: float, name: str | None = None) -> Scorer:
    """Create a threshold check against ``ScoreContext.latency_ms``.

    Args:
        ms: Maximum allowed item latency.
        name: Optional report name.

    Returns:
        A latency threshold scorer.

    Example:
        ```python
        from playback.evals import max_latency

        fast_enough = max_latency(500)
        context = ScoreContext("question", None, "answer", None, 120.0)
        assert fast_enough(context)["pass"] is True
        ```
    """
    return Scorer(name or f"latency<={ms:g}ms", lambda ctx: {"pass": ctx.latency_ms <= ms, "reason": f"{ctx.latency_ms:.0f}ms"})


def max_cost(usd: float, name: str | None = None) -> Scorer:
    """Create a threshold check against ``ScoreContext.cost_usd``.

    Args:
        usd: Maximum allowed cost.
        name: Optional report name.

    Returns:
        A cost threshold scorer.

    Example:
        ```python
        from playback.evals import max_cost

        low_cost = max_cost(0.02)
        context = ScoreContext("question", None, "answer", None, 12.0, cost_usd=0.01)
        assert low_cost(context)["pass"] is True
        ```
    """
    return Scorer(name or f"cost<=${usd:g}", lambda ctx: {"pass": ctx.cost_usd <= usd, "reason": f"${ctx.cost_usd:.5f}"})


def no_errors(name: str = "no_errors") -> Scorer:
    """Create a check that passes only when ``ScoreContext.error`` is empty.

    Args:
        name: Name used in reports and thresholds.

    Returns:
        An agent error scorer.

    Example:
        ```python
        from playback.evals import no_errors

        completed = no_errors()
        context = ScoreContext("question", None, "answer", None, 12.0)
        assert completed(context)["pass"] is True
        ```
    """
    return Scorer(name, lambda ctx: {"pass": ctx.error is None, "reason": str(ctx.error) if ctx.error else None})


def no_tool_errors(name: str = "no_tool_errors") -> Scorer:
    """Create a check that passes when ``ScoreContext.tool_errors`` is zero.

    Args:
        name: Name used in reports and thresholds.

    Returns:
        A tool error scorer.

    Example:
        ```python
        from playback.evals import no_tool_errors

        tools_ok = no_tool_errors()
        context = ScoreContext("question", None, "answer", None, 12.0, tool_errors=0)
        assert tools_ok(context)["pass"] is True
        ```
    """
    return Scorer(name, lambda ctx: {"pass": ctx.tool_errors == 0,
                                     "reason": f"{ctx.tool_errors} failed tool/HTTP call(s)" if ctx.tool_errors else None})


_JUDGE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["score", "reason"],
                 "properties": {"score": {"type": "number"}, "reason": {"type": "string"}}}


def llm_judge(rubric: str, *, name: str = "llm_judge", threshold: float = 0.7, enabled: bool | None = None,
              config=None, complete: Callable[[str], str] | None = None) -> Scorer:
    """Use a model to grade each agent output against a rubric.

    By default the judge is disabled unless ``JUDGE_ENABLED=true``; disabled judges
    are omitted from runs. ``enabled`` overrides that setting.
    Model: JUDGE_PROVIDER / JUDGE_URL / JUDGE_API_KEY / JUDGE_MODEL, each defaulting to the LLM_* value (see
      providers.resolve_judge). `config=` passes a ProviderConfig instead; `complete=` uses your own
      `complete(prompt) -> str` (any other model, a stub) and is always enabled unless `enabled=False`.
    Settings are checked while the evaluation config is built so a misconfigured judge
    fails before items run.

    Args:
        rubric: Instructions describing how the model should grade output.
        name: Name used in reports and thresholds.
        threshold: Minimum score that counts as a pass.
        enabled: Explicitly enable or disable this scorer.
        config: Optional provider configuration.
        complete: Optional completion function for a custom or scripted model.

    Returns:
        A model-backed scorer, disabled when judging is not enabled.

    Example:
        ```python
        from playback.evals import llm_judge

        quality = llm_judge("The response answers the question.", complete=lambda prompt: '{"score": 1, "reason": "ok"}')
        context = ScoreContext("question", "answer", "answer", None, 12.0)
        assert quality(context)["pass"] is True
        ```
    """
    from ..providers import complete as provider_complete
    from ..providers import judge_enabled, resolve_judge

    is_on = enabled if enabled is not None else (complete is not None or judge_enabled())
    if not is_on:
        return Scorer(name, lambda ctx: None, enabled=False, disabled_reason="JUDGE_ENABLED is off")
    cfg = None if complete is not None else (config or resolve_judge())

    def run_complete(prompt: str) -> str:
        if complete is not None:
            return complete(prompt)
        text, *_ = provider_complete(cfg, None, prompt, json_schema=_JUDGE_SCHEMA, schema_name="judgement")
        return text

    def fn(ctx: ScoreContext):
        if ctx.error is not None:
            return None   # the agent crashed: there is no reply to grade (no_errors reports the crash)
        prompt = (f"You are a strict evaluator. Rubric:\n{rubric}\n\nUser input:\n{text_of(ctx.input)}\n\n"
                  f"Agent output:\n{ctx.text}\n"
                  + (f"\nReference / expected:\n{text_of(ctx.expected)}\n" if ctx.expected is not None else "")
                  + '\nReply with ONLY JSON: {"score": <0..1>, "reason": "<one sentence>"}')
        raw = run_complete(prompt)
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return {"pass": False, "score": 0.0, "reason": f"unparseable judge reply: {raw[:80]}"}
        j = json.loads(m.group(0))
        return {"pass": float(j["score"]) >= threshold, "score": float(j["score"]), "reason": j.get("reason")}
    scorer_obj = Scorer(name, fn)
    scorer_obj.judge = cfg  # type: ignore[attr-defined]  (for display: which model grades)
    return scorer_obj
