"""Built-in checks for tests saved from the dashboard, so no scorer has to be written.

A test's ``expected`` value may be:

* a string: the reply must contain it (case ignored);
* a mapping with ``steps`` (``[{"name": ..., "rule": "must" | "once" | "must_not"}]``) and/or ``reply_contains``;
  every other key is compared with the result the agent declares in the ``playback.expected`` span attribute.
"""
from __future__ import annotations

import json
from urllib.parse import urlsplit

from .scorers import ScoreContext, Scorer, no_errors

RESERVED = ("steps", "reply_contains")


def step_names(spans: list[dict]) -> list[str]:
    """List the steps one run took, named the way the run page shows them.

    Args:
        spans: Span dictionaries for one run.

    Returns:
        Tool names, plus ``METHOD /path`` for HTTP calls made outside any tool, in time order.
    """
    by_id = {s["spanId"]: s for s in spans}

    def inside_tool(s: dict) -> bool:
        parent = by_id.get(s.get("parentSpanId"))
        while parent is not None:
            if "gen_ai.tool.name" in parent["attributes"]:
                return True
            parent = by_id.get(parent.get("parentSpanId"))
        return False

    out = []
    for s in sorted(spans, key=lambda s: s["startMs"]):
        a = s["attributes"]
        if "gen_ai.tool.name" in a:
            out.append(str(a["gen_ai.tool.name"]))
        elif "http.request.method" in a and not inside_tool(s):
            out.append(f"{a['http.request.method']} {urlsplit(str(a.get('url.full') or '')).path}")
    return out


def _steps(ctx: ScoreContext):
    rules = ctx.expected.get("steps") if isinstance(ctx.expected, dict) else None
    if not rules:
        return None
    taken = step_names(ctx.spans)
    problems = []
    for rule in rules:
        name, kind = rule.get("name"), rule.get("rule", "must")
        n = taken.count(name)
        if kind == "must" and not n:
            problems.append(f"never did {name}")
        elif kind == "once" and n != 1:
            problems.append(f"did {name} {n} times, expected once")
        elif kind == "must_not" and n:
            problems.append(f"did {name}, but must not")
    return {"pass": not problems, "reason": "; ".join(problems) or None}


def _declared(ctx: ScoreContext):
    raw = ctx.attribute("playback.expected")
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def _same(want, got) -> bool:
    if isinstance(want, (int, float)) and not isinstance(want, bool):
        return isinstance(got, (int, float)) and abs(float(got) - float(want)) < 0.005
    return want == got


def _result(ctx: ScoreContext):
    if not isinstance(ctx.expected, dict):
        return None
    wanted = {k: v for k, v in ctx.expected.items() if k not in RESERVED}
    got = _declared(ctx)
    if not wanted:
        return None
    if ctx.error is not None:
        return {"pass": False, "reason": "the run stopped before reaching a result"}
    if not isinstance(got, dict):
        return None   # the agent declares no result, so there is nothing to compare these fields with
    wrong = [f"{k} was {got.get(k)!r}, expected {v!r}" for k, v in wanted.items() if not _same(v, got.get(k))]
    return {"pass": not wrong, "reason": "; ".join(wrong) or None}


def _reply(ctx: ScoreContext):
    if isinstance(ctx.expected, str):
        want = ctx.expected
    elif isinstance(ctx.expected, dict):
        want = ctx.expected.get("reply_contains")
    else:
        want = None
    if not want:
        return None
    ok = str(want).lower() in ctx.text.lower()
    return {"pass": ok, "reason": None if ok else f"the reply does not mention {want!r}"}


def builtin_checks() -> list[Scorer]:
    """Build the checks applied to every test.

    Returns:
        Scorers for errors, steps, declared result and reply text; each skips tests it does not apply to.
    """
    return [no_errors(), Scorer("steps", _steps), Scorer("result", _result), Scorer("reply", _reply)]
