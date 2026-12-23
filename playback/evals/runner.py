"""Run agent evaluations over datasets and store their results.

Config (a dict, usually returned by `config(ctx)` in an eval config file):
    name         experiment name, e.g. "refund-desk"
    dataset      server dataset name           (or `items`: an inline list of {id?, input, expected?})
    agent        callable(input, AgentContext) -> output   (may be `async def`)
    scorers      list of Scorer
    trials       repeats per item (default 1). An item passes a scorer when >= half its trials pass.
    concurrency  worker threads (default 4)
    thresholds   {scorer_name: min_pass_rate}  -> CI gate
    replay       options for fixtures.Replay: on_miss, on_exhausted, ignore_query_params, ignore_body_keys,
                 tools ("prefer" | "off"), strict_tools
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any
from collections.abc import Callable

from .. import tracing
from ..fixtures import Replay
from ..pricing import cost_usd
from ..server.datasets import normalize_item
from .client import ServerClient, ServerError
from .scorers import ScoreContext, normalize_result, text_of


@dataclass
class AgentContext:
    """Context passed to an agent for one dataset item and trial.

    Example:
        ```python
        from playback.evals import AgentContext

        def agent(value: str, context: AgentContext) -> str:
            return value
        ```
    """
    span: tracing.Span
    item: dict
    trial: int
    label: str
    args: dict = field(default_factory=dict)


MISS_SCORER = "replay_miss"


def _missed(replay: Replay | None) -> str | None:
    """Describe the calls this trial could not replay. A miss fails the case even when the agent caught ReplayMiss."""
    if replay is None or replay.on_miss == "passthrough":
        return None
    misses = replay.stats()["misses"]
    if not misses:
        return None
    more = f" and {len(misses) - 3} more" if len(misses) > 3 else ""
    return f"made a call that is not in the recording: {'; '.join(misses[:3])}{more}"


def _score_misses(scorers: list, items: list[dict], options: dict | None) -> list[str]:
    """List the scorers to report. When any trial missed, the other replayed trials pass the miss check, so its
    rate reads as cases replayed in full out of all replayed cases. Without a miss the check is not reported."""
    names = [s.name for s in scorers]
    trials = [t for i in items for t in i["trials"]]
    if not any(MISS_SCORER in t["scores"] for t in trials):
        return names
    if (options or {}).get("on_miss") != "passthrough":
        for t in trials:
            if t["mode"] == "replay":
                t["scores"].setdefault(MISS_SCORER, {"pass": True, "score": 1.0, "reason": None})
    return [*names, MISS_SCORER]


def _load_dataset(config: dict, client: ServerClient) -> dict:
    if config.get("items") is not None:
        return {"name": config.get("dataset") or "inline", "version": 0, "hash": "inline",
                "items": [normalize_item(i) for i in config["items"]]}
    try:
        d = client.dataset(config["dataset"])
    except ServerError as e:
        if "-> 404" in str(e):
            raise ServerError(f'dataset "{config["dataset"]}" does not exist on {client.base}. Create it first: '
                              f'python -m playback.cli dataset push {config["dataset"]} <file.json>') from None
        raise
    return {"name": d["name"], "version": d["version"], "hash": d["hash"], "items": d["items"]}


def metrics_of(spans: list[dict]) -> dict:
    """Aggregate token use, estimated cost, and failed tool or HTTP calls.

    Args:
        spans: Recorded span dictionaries for one run.

    Returns:
        A metrics mapping with input_tokens, output_tokens, cost_usd, and tool_errors.

    Example:
        ```python
        from playback.evals import metrics_of

        totals = metrics_of([])
        ```
    """
    inp = out = tool_errors = 0
    cost = 0.0
    for s in spans:
        a = s["attributes"]
        if "gen_ai.usage.input_tokens" in a or "gen_ai.usage.output_tokens" in a:
            i, o = a.get("gen_ai.usage.input_tokens") or 0, a.get("gen_ai.usage.output_tokens") or 0
            inp += i
            out += o
            cost += float(a["playback.cost_usd"]) if "playback.cost_usd" in a else \
                cost_usd(a.get("gen_ai.response.model") or a.get("gen_ai.request.model"), i, o)[0]
        if s["status"]["code"] == "error" and ("http.request.method" in a or "gen_ai.tool.name" in a):
            tool_errors += 1
    return {"input_tokens": inp, "output_tokens": out, "cost_usd": cost, "tool_errors": tool_errors}


def active_scorers(scorers: list, log: Callable[[str], None] = lambda m: None) -> list:
    """Select enabled scorers and report each disabled scorer.

    Args:
        scorers: Scorers configured for an experiment.
        log: Receives a short note for each scorer that is skipped.

    Returns:
        Scorers that are enabled for this run.
    """
    out = []
    for s in scorers:
        if getattr(s, "enabled", True):
            out.append(s)
        else:
            log(f"  (scorer {s.name} skipped: {getattr(s, 'disabled_reason', '') or 'disabled'})")
    return out


def _input_attr(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, default=str)


def _run_item(agent: Callable, item: dict, trial: int, label: str, args: dict, span_name: str, attrs: dict) -> tracing.RunResult:
    def body(s: tracing.Span):
        value = tracing._resolve(agent(item["input"], AgentContext(span=s, item=item, trial=trial, label=label, args=args)))
        s.set_attribute("playback.output", text_of(value))
        return value
    return tracing.capture_run(span_name, {"playback.input": _input_attr(item["input"]), **attrs}, body)


def run_experiment(config: dict, *, client: ServerClient, label: str = "default", args: dict | None = None,
                   live: bool = False, strict_replay: bool = False, log: Callable[[str], None] = lambda m: None,
                   only: list[str] | None = None, progress: Callable[[dict], None] | None = None) -> dict:
    """Evaluate configured dataset items and upload the resulting experiment.

    Each item runs the configured number of trials. By default, recorded fixtures
    are replayed so comparisons reflect agent changes instead of external changes.

    Args:
        config: Evaluation name, dataset or inline items, agent, scorers, and options.
        client: Playback server client used to load data and store results.
        label: Version label attached to this experiment.
        args: Optional arguments passed to each agent invocation.
        live: Run without fixture replay when true.
        strict_replay: Reject items that have no recorded trace.
        log: Receives progress and replay warnings.
        only: Optional item IDs to include from the dataset.
        progress: Receives completion updates after each item.

    Returns:
        Experiment ID, summary, item results, dataset metadata, and links.

    Raises:
        ServerError: If a requested dataset item is missing.

    Example:
        ```python
        from playback.evals import run_experiment

        result = run_experiment(config, client=client)
        ```
    """
    args = args or {}
    ds = _load_dataset(config, client)
    if only:
        wanted = set(only)
        missing = wanted - {i["id"] for i in ds["items"]}
        if missing:
            raise ServerError(f"item(s) not in dataset {ds['name']}: {', '.join(sorted(missing))}")
        ds = {**ds, "items": [i for i in ds["items"] if i["id"] in wanted]}
    trials = int(config.get("trials", 1))
    scorers = active_scorers(config["scorers"], log)
    cache: dict[str, tuple[list[dict], list[dict]]] = {}

    def recording_for(trace_id: str) -> tuple[list[dict], list[dict]]:
        if trace_id not in cache:
            cache[trace_id] = client.recording(trace_id)
        return cache[trace_id]

    def task(item: dict) -> dict:
        rec = {"itemId": item["id"], "itemHash": item["hash"], "input": item["input"], "expected": item.get("expected"), "trials": []}
        replaying = not live and bool(item.get("traceId"))
        if not live and not item.get("traceId"):
            if strict_replay:
                raise RuntimeError(f'item {item["id"]} has no recorded trace; run "dataset record" first or drop --strict-replay')
            log(f"  ! {item['id']}: no recorded fixtures, running live")
        for trial in range(trials):
            if replaying:
                http_fixtures, tool_fixtures = recording_for(item["traceId"])
                replay = Replay.from_options(http_fixtures, config.get("replay"), tool_fixtures)
            else:
                replay = None
            attrs = {"playback.experiment": f"{config['name']}/{label}", "service.version": label}
            if replay is not None:
                attrs["playback.recording"] = item["traceId"]  # which recording this trial replayed
            if replay is not None:
                with tracing.replaying(replay):
                    r = _run_item(config["agent"], item, trial, label, args, "experiment.item", attrs)
            else:
                r = _run_item(config["agent"], item, trial, label, args, "experiment.item", attrs)
            m = metrics_of(r.spans)
            ctx = ScoreContext(input=item["input"], expected=item.get("expected"), output=r.value, error=r.error,
                               latency_ms=r.latency_ms, spans=r.spans, trace_id=r.trace_id, **m)
            scores = {}
            for sc in scorers:
                try:
                    res = normalize_result(sc(ctx))
                    if res is not None:
                        scores[sc.name] = res
                except Exception as e:
                    scores[sc.name] = {"pass": False, "score": 0.0, "reason": f"scorer error: {e}"}
            missed = _missed(replay)
            if missed:
                scores[MISS_SCORER] = {"pass": False, "score": 0.0, "reason": missed}
            rec["trials"].append({
                "output": None if r.error else text_of(r.value), "error": str(r.error) if r.error else None,
                "traceId": r.trace_id, "latencyMs": r.latency_ms,
                "inputTokens": m["input_tokens"], "outputTokens": m["output_tokens"], "costUsd": m["cost_usd"],
                "toolErrors": m["tool_errors"], "mode": "replay" if replay else "live",
                "replay": replay.stats() if replay else None, "scores": scores,
                **({"recordingTraceId": item["traceId"]} if replay is not None else {}),
            })
        return rec

    done = {"n": 0}

    def tracked(item: dict) -> dict:
        rec = task(item)
        if progress is not None:
            done["n"] += 1
            progress({"done": done["n"], "total": len(ds["items"]), "itemId": item["id"]})
        return rec

    with ThreadPoolExecutor(max_workers=int(config.get("concurrency", 4))) as pool:
        items = list(pool.map(tracked, ds["items"]))
    tracing.flush()
    scorer_names = _score_misses(scorers, items, config.get("replay"))
    saved = client.post("/api/experiments", {
        "name": config["name"], "label": label, "datasetName": ds["name"], "datasetVersion": ds["version"],
        "datasetHash": ds["hash"], "mode": "live" if live else "replay", "trials": trials, "args": args,
        "scorers": scorer_names, "items": items,
        "replay": dict(config.get("replay") or {}),
    })
    return {"id": saved["id"], "summary": saved["summary"], "items": items, "dataset": ds, "links": saved.get("links") or {}}


def record_dataset(config: dict, *, client: ServerClient, log: Callable[[str], None] = lambda m: None,
                   only: list[str] | None = None, progress: Callable[[dict], None] | None = None) -> dict:
    """Record live dataset runs and attach their trace IDs to the dataset items.

    Recording makes real tool and network calls, so use a healthy sandbox. A run
    that raises still produces a useful trace and is included in ``recordErrors``.

    Args:
        config: Evaluation configuration with dataset and agent definitions.
        client: Playback server client used to read and update the dataset.
        log: Receives a summary for each recorded item.
        only: Optional item IDs to record; other items remain unchanged.
        progress: Receives completion updates after each selected item.

    Returns:
        Updated dataset data with a ``recordErrors`` list for agent failures.

    Example:
        ```python
        from playback.evals import record_dataset

        updated = record_dataset(config, client=client)
        ```
    """
    ds = _load_dataset(config, client)
    wanted = set(only or [])
    errors: list[dict] = []
    done = {"n": 0}

    def task(item: dict) -> dict:
        if wanted and item["id"] not in wanted:
            return item
        r = _run_item(config["agent"], item, 0, "record", {}, "record.item",
                      {"playback.experiment": f"{config['name']}/record"})
        note = f"  (agent raised: {r.error})" if r.error else ""
        if r.error:
            errors.append({"itemId": item["id"], "error": str(r.error)})
        n_http = sum(1 for s in r.spans if 'playback.fixture' in s['attributes'])
        n_tool = sum(1 for s in r.spans if 'playback.tool_fixture' in s['attributes'])
        tools_note = f" + {n_tool} tool result(s)" if n_tool else ""
        log(f"  recorded {item['id']:<22} -> trace {r.trace_id[:8]}  {n_http} fixture(s){tools_note}{note}")
        if progress is not None:
            done["n"] += 1
            progress({"done": done["n"], "total": len(wanted) or len(ds["items"]), "itemId": item["id"]})
        out = {**item, "traceId": r.trace_id}
        out.pop("recordError", None)
        if r.error:
            out["recordError"] = str(r.error)[:500]  # metadata only: the dataset version does not change
        return out

    with ThreadPoolExecutor(max_workers=int(config.get("concurrency", 4))) as pool:
        items = list(pool.map(task, ds["items"]))
    tracing.flush()
    result = client.put_dataset(ds["name"], items)
    result["recordErrors"] = errors
    return result
