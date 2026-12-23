"""Monitors: compare each agent's most recent production runs with that agent's own earlier baseline.

Experiment and replay traces are excluded, so test runs never pollute production health.
"""
from __future__ import annotations

import math

from ..stats import psi, quantile

DEFAULTS = {
    "window": 20,          # the most recent runs per agent are "recent"
    "min_baseline": 10,    # earlier runs needed for a baseline
    "error_rate": 0.10,    # alert when the recent error rate exceeds this
    "tool_error_rate": 0.15,  # alert when this share of recent runs had tool/HTTP errors
    "psi_warn": 0.10,      # PSI: < 0.1 stable, 0.1-0.25 moderate shift, > 0.25 drift
    "psi_alert": 0.25,
    "outlier_factor": 1.5,  # outlier = slower than baseline p95 x factor
    "outlier_min": 2,       # ...and at least this many of them in the window
}


def _group(s: dict) -> str:
    return s.get("agent") or s.get("service") or s["name"]


def run_checks(summaries: list[dict], cfg: dict | None = None) -> list[dict]:
    """Compare recent production runs with their own earlier baselines.

    Args:
        summaries: Trace summary mappings to evaluate.
        cfg: Optional threshold overrides for the monitoring rules.

    Returns:
        Alerts raised by the configured drift, error, and latency checks.
    """
    c = {**DEFAULTS, **(cfg or {})}
    prod = sorted((s for s in summaries if not s.get("experiment") and not s.get("replayed")), key=lambda s: s["startMs"])
    groups: dict[str, list[dict]] = {}
    for s in prod:
        groups.setdefault(_group(s), []).append(s)

    alerts: list[dict] = []
    for group, runs in groups.items():
        if len(runs) < c["min_baseline"] + 5:
            continue
        recent = runs[-c["window"]:]
        baseline = runs[: len(runs) - len(recent)]
        if len(baseline) < c["min_baseline"]:
            continue
        fingerprint = recent[-1]["traceId"]

        def alert(kind, severity, message, value, traces=()):
            alerts.append({"key": f"{kind}:{group}", "fingerprint": fingerprint, "type": kind, "severity": severity,
                           "group": group, "message": message, "value": value, "traces": list(traces)[:10]})

        failed = [s for s in recent if s["status"] == "error"]
        er = len(failed) / len(recent)
        if er > c["error_rate"]:
            alert("error-rate", "critical", f"{group}: {er:.0%} of the last {len(recent)} runs failed", er,
                  [s["traceId"] for s in failed])

        tool_failed = [s for s in recent if s["toolErrors"] > 0]
        ter = len(tool_failed) / len(recent)
        if ter > c["tool_error_rate"]:
            alert("tool-errors", "warning", f"{group}: {ter:.0%} of the last {len(recent)} runs had tool/HTTP errors", ter,
                  [s["traceId"] for s in tool_failed])

        for label, pick in (("latency", lambda s: s["durationMs"]), ("tokens", lambda s: s["inputTokens"] + s["outputTokens"])):
            v = psi([pick(s) for s in baseline], [pick(s) for s in recent])
            if not math.isnan(v) and v > c["psi_warn"]:
                alert(f"drift-{label}", "critical" if v > c["psi_alert"] else "warning",
                      f"{group}: {label} distribution drifted from baseline (PSI {v:.2f})", v)

        p95 = quantile(sorted(s["durationMs"] for s in baseline), 0.95)
        slow = [s for s in recent if s["durationMs"] > p95 * c["outlier_factor"]]
        if len(slow) >= c["outlier_min"]:
            alert("outliers", "info", f"{group}: {len(slow)} recent runs are slower than baseline p95 x{c['outlier_factor']} ({p95:.0f}ms)",
                  len(slow), [s["traceId"] for s in slow])
    return alerts


def deliver(alerts: list[dict], log=print) -> None:
    """Log one digest of newly recorded monitor alerts to the server output.

    Args:
        alerts: New alerts to deliver in one digest.
        log: Callable that receives the digest text.
    """
    if not alerts:
        return
    text = f"*playback digest* - {len(alerts)} new alert(s)\n" + "\n".join(f"- [{a['severity']}] {a['message']}" for a in alerts)
    log(text)
