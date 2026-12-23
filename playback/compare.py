"""Compare experiment outcomes for the CLI and server."""
from __future__ import annotations

from .stats import mcnemar, mean, wilson


def item_passed(item: dict, scorer: str) -> bool | None:
    """Determine whether a scorer passes an item's trials.

    Args:
        item: Experiment item containing trial score records.
        scorer: Score name to evaluate.

    Returns:
        True or False when the scorer ran, otherwise None.
    """
    trials = [t for t in item["trials"] if (t.get("scores") or {}).get(scorer)]
    if not trials:
        return None
    return sum(1 for t in trials if t["scores"][scorer]["pass"]) / len(trials) >= 0.5


def summarize_experiment(items: list[dict], scorer_names: list[str]) -> dict:
    """Summarize trial outcomes and scorer rates for one experiment.

    Args:
        items: Experiment items with their trial results.
        scorer_names: Score names included in the summary.

    Returns:
        Counts, aggregate metrics, and Wilson intervals by scorer.
    """
    scorers = {}
    for name in scorer_names:
        k = n = 0
        score_sum, score_n = 0.0, 0
        for it in items:
            for t in it["trials"]:
                s = (t.get("scores") or {}).get(name)
                if not s:
                    continue
                n += 1
                k += 1 if s["pass"] else 0
                if isinstance(s.get("score"), (int, float)):
                    score_sum += s["score"]
                    score_n += 1
        w = wilson(k, n)
        scorers[name] = {"n": n, "passes": k, "rate": w["p"], "lo": w["lo"], "hi": w["hi"],
                         "meanScore": score_sum / score_n if score_n else None}
    trials = [t for i in items for t in i["trials"]]
    return {
        "items": len(items),
        "trials": len(trials),
        "errors": sum(1 for t in trials if t.get("error")),
        "meanLatencyMs": mean([t.get("latencyMs") or 0 for t in trials]),
        "totalCostUsd": sum(t.get("costUsd") or 0 for t in trials),
        "totalTokens": sum((t.get("inputTokens") or 0) + (t.get("outputTokens") or 0) for t in trials),
        "scorers": scorers,
    }


def compare_experiments(a: dict, b: dict, alpha: float = 0.05) -> dict:
    """Compare a candidate experiment with its baseline.

    Args:
        a: Baseline experiment summary.
        b: Candidate experiment summary.
        alpha: Significance threshold for paired comparisons.

    Returns:
        Paired scorer results, excluded items, and verdicts.

    Raises:
        KeyError: If an experiment lacks required comparison fields.

    Example:
        ```python
        result = compare_experiments(baseline, candidate)
        print(result["pairedItems"])
        ```

    Only items present in both with an identical content hash are paired, so an edited dataset item can never
    masquerade as a regression. Per scorer, McNemar's paired test on the items where the scorer applied to both.
    verdict: "regression" | "improvement" | "no significant change".
    """
    b_by_id = {i["itemId"]: i for i in b["items"]}
    pairs, excluded = [], []
    for ia in a["items"]:
        ib = b_by_id.get(ia["itemId"])
        if ib is None:
            excluded.append({"itemId": ia["itemId"], "reason": "missing in candidate"})
        elif ib.get("itemHash") != ia.get("itemHash"):
            excluded.append({"itemId": ia["itemId"], "reason": "item content changed"})
        else:
            pairs.append((ia, ib))

    scorers = {}
    for name, bs in b["summary"]["scorers"].items():
        as_ = a["summary"]["scorers"].get(name)
        if not as_:
            continue
        if as_.get("n") == 0 or bs.get("n") == 0:
            continue   # the scorer applied to no item on one side: there is no rate to compare (not a drop to 0%)
        both = both_fail = 0
        regressed, improved = [], []
        for ia, ib in pairs:
            pa, pb = item_passed(ia, name), item_passed(ib, name)
            if pa is None or pb is None:
                continue
            if pa and pb:
                both += 1
            elif not pa and not pb:
                both_fail += 1
            elif pa and not pb:
                regressed.append(ia["itemId"])
            else:
                improved.append(ia["itemId"])
        test = mcnemar(len(regressed), len(improved))
        if test["p"] < alpha:
            verdict = "improvement" if len(improved) > len(regressed) else "regression"
        else:
            verdict = "no significant change"
        scorers[name] = {
            "baselineRate": as_["rate"], "candidateRate": bs["rate"], "delta": bs["rate"] - as_["rate"],
            "pairs": len(pairs), "bothPass": both, "bothFail": both_fail,
            "regressions": len(regressed), "improvements": len(improved),
            "regressedItems": regressed, "improvedItems": improved,
            "p": test["p"], "method": test["method"], "verdict": verdict,
        }
    return {"baseline": a.get("id"), "candidate": b.get("id"), "pairedItems": len(pairs), "excluded": excluded, "scorers": scorers}
