"""CI gates and the console report used by the CLI and the example walkthrough."""
from __future__ import annotations


def pct(x: float) -> str:
    """Format a ratio as a whole-number percentage.

    Args:
        x: Ratio to express as a percentage.

    Returns:
        Percentage text without a decimal fraction.
    """
    return f"{x * 100:3.0f}%"


def fmt_ms(x: float) -> str:
    """Format latency in milliseconds or seconds, depending on its size.

    Args:
        x: Latency value in milliseconds.

    Returns:
        Compact duration text.
    """
    return f"{x / 1000:.2f}s" if x >= 1000 else f"{x:.0f}ms"


def evaluate_gates(summary: dict, comparison: dict | None, *, minimums: dict | None = None,
                   fail_on_regression: bool = False) -> list[str]:
    """Return threshold and regression failures for an experiment.

    Args:
        summary: Candidate experiment summary containing scorer rates.
        comparison: Optional baseline comparison with regression verdicts.
        minimums: Optional minimum pass rates keyed by scorer name.
        fail_on_regression: Whether regression verdicts should fail the gate.

    Returns:
        Failure descriptions, or an empty list when all gates pass.

    Example:
        ```python
        from playback.evals import evaluate_gates

        failures = evaluate_gates({"scorers": {}}, None)
        ```
    """
    fails = []
    for name, floor in (minimums or {}).items():
        s = summary["scorers"].get(name)
        if not s:
            fails.append(f'threshold: scorer "{name}" not found')
        elif s["n"] == 0:
            continue  # the scorer did not apply to any item in this dataset: nothing to gate on
        elif s["rate"] < floor:
            fails.append(f"threshold: {name} {pct(s['rate']).strip()} < required {pct(floor).strip()}")
    if fail_on_regression and comparison:
        for name, x in comparison["scorers"].items():
            if x["verdict"] == "regression":
                fails.append(f"regression: {name} {x['regressions']} item(s) regressed, {x['improvements']} improved "
                             f"(McNemar p={x['p']:.4f})")
    return fails


def print_summary(exp_id: str, summary: dict, label: str) -> None:
    """Print the item, latency, cost, and scorer results for an experiment.

    Args:
        exp_id: Experiment identifier shown in the heading.
        summary: Summary fields returned by the experiment API.
        label: Agent version label shown with the experiment.
    """
    s = summary
    per = s["trials"] // s["items"] if s["items"] else 0
    print(f"\nExperiment {exp_id}  [{label}]  {s['items']} items x {per} trial(s)  errors={s['errors']}  "
          f"mean latency {fmt_ms(s['meanLatencyMs'])}  cost ${s['totalCostUsd']:.5f}")
    for name, x in s["scorers"].items():
        if x["n"] == 0:
            print(f"  {name:<26}  n/a  (did not apply to any item)")
            continue
        print(f"  {name:<26} {pct(x['rate'])}  ({x['passes']}/{x['n']})  95% CI {pct(x['lo']).strip()}-{pct(x['hi']).strip()}")


def print_comparison(c: dict) -> None:
    """Print paired scorer changes and regression test outcomes.

    Args:
        c: Comparison result containing baseline and candidate scorer data.
    """
    excl = f", {len(c['excluded'])} excluded" if c["excluded"] else ""
    print(f"\nComparison {c['baseline']} -> {c['candidate']}  ({c['pairedItems']} paired items{excl}; McNemar, alpha 0.05)")
    for name, x in c["scorers"].items():
        d = x["delta"] * 100
        print(f"  {name:<26} {pct(x['baselineRate'])} -> {pct(x['candidateRate'])}  ({'+' if d >= 0 else ''}{d:.0f}pp)  "
              f"regressed {x['regressions']}, improved {x['improvements']}, p={x['p']:.4f}  => {x['verdict'].upper()}")
        if x["regressedItems"]:
            more = " ..." if len(x["regressedItems"]) > 8 else ""
            print(f"      regressed: {', '.join(x['regressedItems'][:8])}{more}")
