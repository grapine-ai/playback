"""Suggestions drafted from production traces. Nothing is applied until a human approves it.

* regression-test: a failed or degraded run becomes a draft dataset item. Its recorded fixtures come with it (via the
  item's traceId), so the failure becomes a permanent, deterministic test.
* flaky-dependency: a host that keeps returning errors. Informational: replay its recordings in tests.
"""
from __future__ import annotations

from .datasets import upsert_items

REGRESSIONS_DATASET = "regressions"


def build_suggestions(store, summaries: list[dict]) -> list[dict]:
    """Draft regression-test suggestions and repeated failing-host alerts.

    Args:
        store: Server store used to find spans and suggestion state.
        summaries: Trace summary mappings available to the server.

    Returns:
        Suggestion mappings carrying their current open, approved, or dismissed state.
    """
    out = []
    state = store.db["suggestionState"]
    prod = [s for s in summaries if not s.get("experiment") and not s.get("replayed")]
    bad = sorted((s for s in prod if s["status"] != "ok" and s.get("input")), key=lambda s: -s["startMs"])[:25]
    for s in bad:
        sid = f"reg:{s['traceId']}"
        err = f" ({s['errorMessage']})" if s.get("errorMessage") else ""
        out.append({
            "id": sid, "type": "regression-test", "status": state.get(sid, "open"),
            "title": "Turn this failed run into a regression test",
            "detail": f"Run {s['traceId'][:8]} was {s['status']}{err} for input \"{s['input'][:90]}\". Approving adds it to "
                      f"dataset \"{REGRESSIONS_DATASET}\" with its {s['fixtures']} recorded fixture(s); then set the expected outcome.",
            "traceId": s["traceId"],
        })
    hosts: dict[str, int] = {}
    for s in prod:
        if not s["toolErrors"]:
            continue
        for sp in store.spans_of(s["traceId"]):
            if "http.request.method" in sp["attributes"] and sp["status"]["code"] == "error":
                h = sp["attributes"].get("server.address", "unknown")
                hosts[h] = hosts.get(h, 0) + 1
    for host, n in sorted(hosts.items(), key=lambda kv: -kv[1]):
        if n < 2:
            continue
        sid = f"flaky:{host}"
        out.append({"id": sid, "type": "flaky-dependency", "status": state.get(sid, "open"),
                    "title": f"Dependency {host} is flaky",
                    "detail": f"{n} failed HTTP calls to {host} in production. Tests replay recorded responses by default, "
                              f"so CI does not depend on it; record a failing exchange to test how the agent copes."})
    return out


def root_input(store, trace_id: str):
    """Find the recorded input used when drafting a regression dataset item.

    Args:
        store: Server store containing spans.
        trace_id: Trace whose root input should be recovered.

    Returns:
        The recorded input, or None if the trace has no input attribute.
    """
    for sp in store.spans_of(trace_id):
        if "playback.input" in sp["attributes"]:
            return sp["attributes"]["playback.input"]
    return None


def approve(store, suggestion: dict) -> dict:
    """Record approval and add regression suggestions to the regressions dataset.

    Args:
        store: Server store that owns suggestion and dataset state.
        suggestion: Suggestion mapping selected for approval.

    Returns:
        An ``ok`` result, with dataset item and version details for regression tests.
    """
    if suggestion["type"] != "regression-test":
        store.db["suggestionState"][suggestion["id"]] = "approved"
        store.save()
        return {"ok": True}
    trace_id = suggestion["traceId"]
    item_id = f"trace-{trace_id[:8]}"
    v = upsert_items(store, REGRESSIONS_DATASET, [{"id": item_id, "input": root_input(store, trace_id), "expected": None,
                                                    "traceId": trace_id, "source": "suggestion"}])
    store.db["suggestionState"][suggestion["id"]] = "approved"
    store.save()
    return {"ok": True, "dataset": REGRESSIONS_DATASET, "itemId": item_id, "version": v["version"]}
