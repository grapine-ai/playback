"""Build the ship-or-hold verdict shown above an experiment comparison."""
from __future__ import annotations

import math

Z = 1.96
MIN_SAFE_CASES = 5


def paired_delta(regressions: int, improvements: int, n: int) -> dict:
    """Compute the paired pass-rate delta with an approximate 95% interval.

    Args:
        regressions: Cases that passed for the baseline and failed for the candidate.
        improvements: Cases that failed for the baseline and passed for the candidate.
        n: Paired cases the scorer applied to on both sides.

    Returns:
        ``points``, ``lo`` and ``hi`` in percentage points, with bounds clamped to [-100, 100].
        A non-positive ``n`` yields zeros.

    Example:
        ```python
        from playback.server.verdict import paired_delta

        delta = paired_delta(8, 0, 24)
        print(round(delta["points"], 1))
        ```
    """
    if n <= 0:
        return {"points": 0.0, "lo": 0.0, "hi": 0.0}
    d = (improvements - regressions) / n
    var = (regressions + improvements - (improvements - regressions) ** 2 / n) / n ** 2
    se = math.sqrt(max(var, 0.0))
    return {"points": d * 100, "lo": max(-1.0, d - Z * se) * 100, "hi": min(1.0, d + Z * se) * 100}


def _fmt_p(p: float) -> str:
    if p < 0.0001:
        return "< 0.0001"
    return f"{p:.4f}"


def build_verdict(c: dict) -> dict:
    """Summarize a comparison as a state, a headline and per-scorer rows.

    Args:
        c: Comparison result from ``compare_experiments`` with ``pairedItems`` and ``scorers``.

    Returns:
        A verdict mapping with ``state``, ``headline``, sorted ``regressedItems`` and
        ``improvedItems``, and per-scorer ``scorers`` rows carrying their delta interval.

    Example:
        ```python
        from playback.server.verdict import build_verdict

        result = build_verdict({"pairedItems": 0, "scorers": {}})
        print(result["state"])
        ```
    """
    rows, regressed, improved = [], set(), set()
    for name, s in c["scorers"].items():
        n = s["bothPass"] + s["bothFail"] + s["regressions"] + s["improvements"]
        rows.append({"scorer": name, "verdict": s["verdict"], "p": s["p"], "n": n,
                     "baselineRate": s["baselineRate"], "candidateRate": s["candidateRate"],
                     "regressions": s["regressions"], "improvements": s["improvements"],
                     "delta": paired_delta(s["regressions"], s["improvements"], n)})
        regressed.update(s["regressedItems"])
        improved.update(s["improvedItems"])
    improved -= regressed
    significant = [r for r in rows if r["verdict"] == "regression"]
    if c["pairedItems"] == 0 or not rows:
        state = "insufficient"
        headline = "Nothing to compare: no items are shared by both experiments"
    elif significant:
        state = "regression"
        p = min(r["p"] for r in significant)
        headline = f"Don't ship: {len(regressed)} of {c['pairedItems']} cases got worse (p = {_fmt_p(p)})"
    elif regressed:
        state = "caution"
        p = min(r["p"] for r in rows if r["regressions"] > 0)
        headline = f"Careful: {len(regressed)} cases got worse, but not enough to be sure (p = {_fmt_p(p)})"
    elif c["pairedItems"] < MIN_SAFE_CASES and not improved:
        state = "insufficient"
        headline = f"No case got worse, but {c['pairedItems']} case(s) are too few to call it safe"
    else:
        state = "safe"
        if improved:
            headline = f"Safe to ship: no case got worse, {len(improved)} improved"
        else:
            headline = f"Safe to ship: no case got worse across {c['pairedItems']} cases"
    return {"state": state, "headline": headline, "regressedItems": sorted(regressed),
            "improvedItems": sorted(improved), "scorers": rows}
