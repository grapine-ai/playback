"""playback-eval: run experiments, record fixtures, manage datasets, gate CI.

    python -m playback.cli run <eval_config.py> [--label L] [--baseline LABEL|exp_id] [--live] [--strict-replay]
                               [--set k=v]... [--trials N] [--fail-on-regression] [--min scorer=0.9]... [--json (only JSON on stdout)]
                               [--only item_id,item_id]
    python -m playback.cli dataset push <name> <file.json>     create/update a dataset from [{id?, input, expected?}]
    python -m playback.cli dataset record <name> <eval_config.py> [--only id,id]   run items LIVE once, attach fixtures
    python -m playback.cli replay <trace_id> <eval_config.py> [--label L] [--set k=v]...  replay one recorded run
    python -m playback.cli dataset list
    python -m playback.cli compare <baseline_exp_id> <candidate_exp_id>
    python -m playback.cli list [--name N]

Global: --server URL (default $PLAYBACK_INGEST_URL or http://localhost:4318), --key KEY ($PLAYBACK_API_KEY),
        --result-file PATH (write a JSON summary of the command's result, used by playback-connector)
Exit codes: 0 ok, 1 gate failed (threshold or significant regression), 2 usage/runtime error.

An eval config is a Python file that defines `config(ctx) -> dict` (ctx has .label and .args) or a `CONFIG` dict.
See playback/evals/runner.py for the keys.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import sys
from types import SimpleNamespace
from urllib.parse import urlencode

from . import tracing
from .compare import compare_experiments
from .evals.client import ServerClient
from .evals.gates import evaluate_gates, pct, print_comparison, print_summary
from .evals.runner import record_dataset, run_experiment


def load_config(path: str, label: str, args: dict) -> dict:
    """Load a named evaluation configuration for one CLI run.

    Args:
        path: Python file containing `config(ctx)` or `CONFIG`.
        label: Label applied to the run.
        args: User arguments forwarded to the config factory.

    Returns:
        Loaded configuration mapping.

    Raises:
        SystemExit: If the configuration cannot be loaded or is incomplete.

    Args:
    """
    path = os.path.abspath(path)
    candidates = [os.getcwd(), os.path.dirname(path)]
    # Walk up package ancestors so `from playback_examples...` (or any
    # packaged eval config) imports even when the package isn't pip-installed
    # and the command runs from inside its own folder (e.g. refund_desk/).
    d = os.path.dirname(path)
    while os.path.isfile(os.path.join(d, "__init__.py")):
        d = os.path.dirname(d)
    candidates.append(d)
    for p in candidates:
        if p and p not in sys.path:
            sys.path.insert(0, p)
    spec = importlib.util.spec_from_file_location("playback_eval_config", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if hasattr(mod, "config"):
        cfg = mod.config(SimpleNamespace(label=label, args=args))
    elif hasattr(mod, "CONFIG"):
        cfg = mod.CONFIG
    else:
        raise SystemExit(f"{path}: define config(ctx) or CONFIG")
    missing = [k for k in ("name", "agent", "scorers") if k not in cfg]
    if missing:
        raise SystemExit(f"{path}: config is missing {', '.join(missing)}")
    return cfg


def find_baseline(client: ServerClient, name: str, dataset: str, label: str, selector: str | None, self_id: str) -> dict | None:
    """Find a prior experiment suitable for a paired comparison.

    Args:
        client: Server API client.
        name: Experiment name to match.
        dataset: Dataset name to match.
        label: Current experiment label.
        selector: Explicit experiment ID or label, when supplied.
        self_id: ID excluded from baseline candidates.

    Returns:
        Matching baseline experiment or None when none exists.

    Args:

    """
    if not selector:
        return None  # baseline is explicit only; never assumed from other runs
    if selector.startswith("exp_"):
        return client.get(f"/api/experiments/{selector}")
    q = {"name": name, "datasetName": dataset, "label": selector}
    rows = client.get(f"/api/experiments?{urlencode(q)}")["experiments"]
    cand = next((e for e in rows if e["id"] != self_id), None)
    return client.get(f"/api/experiments/{cand['id']}") if cand else None


def _print_links(links: dict | None) -> None:
    """A server that knows its public address returns links to the results; the local server returns none.
    """
    if not links:
        return
    names = {"experiment": "experiment", "compare": "compare with baseline", "replays": "replays"}
    print("\nLinks:")
    for k, url in links.items():
        print(f"  {names.get(k, k):<22} {url}")


def build_parser() -> argparse.ArgumentParser:
    """Build the playback-eval argument parser without side effects.

    Returns:
        Parser for the playback-eval command and its sub-commands.
    """
    p = argparse.ArgumentParser(prog="playback-eval", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--server", default=None)
    p.add_argument("--key", default=None)
    p.add_argument("--result-file", default=None)
    sub = p.add_subparsers(dest="cmd")

    run = sub.add_parser("run", help="run an experiment (replay by default)")
    run.add_argument("config")
    run.add_argument("--label")
    run.add_argument("--baseline")
    run.add_argument("--live", action="store_true")
    run.add_argument("--strict-replay", action="store_true")
    run.add_argument("--set", action="append", default=[], metavar="K=V")
    run.add_argument("--trials", type=int)
    run.add_argument("--fail-on-regression", action="store_true")
    run.add_argument("--min", action="append", default=[], metavar="SCORER=RATE")
    run.add_argument("--json", action="store_true", help="print only the result as JSON on stdout (progress goes to stderr)")
    run.add_argument("--only", default=None, metavar="ITEM_ID[,ITEM_ID]")

    rp = sub.add_parser("replay", help="replay one recorded run (any trace with recordings)")
    rp.add_argument("trace_id")
    rp.add_argument("config")
    rp.add_argument("--label")
    rp.add_argument("--set", action="append", default=[], metavar="K=V")
    rp.add_argument("--item", default=None, metavar="DATASET:ITEM_ID",
                    help="score against this dataset item's expected outcome (the run must be its recording or any run)")

    ds = sub.add_parser("dataset", help="push | record | list")
    ds.add_argument("action", choices=["push", "record", "list"])
    ds.add_argument("name", nargs="?")
    ds.add_argument("file", nargs="?")
    ds.add_argument("--only", default=None, metavar="ITEM_ID[,ITEM_ID]")

    ck = sub.add_parser("check", help="run a registered @pb.agent against its recorded tests")
    ck.add_argument("--agent", help="agent name; optional when only one is registered")
    ck.add_argument("--version", help="one of the versions the agent declares")
    ck.add_argument("--record", default=None, metavar="DATASET:ITEM_ID",
                    help="instead of checking, record this one test again LIVE (use a test backend)")

    cmp_ = sub.add_parser("compare", help="compare two experiments")
    cmp_.add_argument("baseline")
    cmp_.add_argument("candidate")

    ls = sub.add_parser("list", help="list experiments")
    ls.add_argument("--name")
    return p


def main(argv: list[str] | None = None) -> int:
    """Run the selected evaluation command and report its outcome.

    Args:
        argv: Optional argument vector; defaults to process arguments.

    Returns:
        Exit status for the selected command.

    Args:

    """
    from .env import load_env
    load_env()   # .env in the current folder (or $PLAYBACK_ENV_FILE); real environment variables win
    p = build_parser()
    a = p.parse_args(argv)
    if a.server is None:
        a.server = os.environ.get("PLAYBACK_INGEST_URL", "http://localhost:4318")
    if a.key is None:
        a.key = os.environ.get("PLAYBACK_API_KEY", "pb_dev")
    client = ServerClient(a.server, a.key)
    result: dict = {"command": a.cmd}

    def finish(code: int) -> int:
        if a.result_file:
            result["exitCode"] = code
            with open(a.result_file, "w", encoding="utf-8") as f:
                json.dump(result, f, default=str)
        return code

    def only_list(v: str | None) -> list[str] | None:
        return [x.strip() for x in v.split(",") if x.strip()] if v else None

    if a.cmd == "check":
        return _check(a, client, result, finish)

    if a.cmd == "list":
        rows = client.get("/api/experiments" + (f"?{urlencode({'name': a.name})}" if a.name else ""))["experiments"]
        for e in rows:
            scores = " ".join(f"{n}={pct(s['rate']).strip()}" for n, s in e["summary"]["scorers"].items())
            print(f"{e['id']}  {e['name']}[{e['label']}]  {e['datasetName']} v{e['datasetVersion']}  {e['mode']}  {scores}")
        return finish(0)

    if a.cmd == "compare":
        print_comparison(client.get(f"/api/compare?{urlencode({'a': a.baseline, 'b': a.candidate})}"))
        return finish(0)

    if a.cmd == "dataset":
        if a.action == "list":
            for d in client.get("/api/datasets")["datasets"]:
                print(f"{d['name']}  v{d['version']}  {d['items']} items ({d['withFixtures']} with fixtures)  {d['hash']}")
            return finish(0)
        if not a.name or not a.file:
            p.error(f"dataset {a.action} needs <name> <file>")
        if a.action == "push":
            with open(a.file, encoding="utf-8") as f:
                raw = json.load(f)
            v = client.put_dataset(a.name, raw if isinstance(raw, list) else raw["items"])
            print(f'dataset "{a.name}" is now v{v["version"]} ({len(v["items"])} items, hash {v["hash"]})')
            return finish(0)
        tracing.init(a.server, api_key=a.key, service_name="dataset-record")
        cfg = load_config(a.file, "record", {})
        v = record_dataset({**cfg, "dataset": a.name, "items": None}, client=client, log=print, only=only_list(a.only),
                           progress=lambda p_: print(f"[progress] {p_['done']}/{p_['total']}", flush=True))
        tracing.shutdown()
        result.update({"dataset": a.name, "version": v["version"], "recordErrors": v.get("recordErrors") or [],
                       "recorded": sum(1 for i in v["items"] if i.get("traceId"))})
        n_err = len(v.get("recordErrors") or [])
        print(f'dataset "{a.name}" v{v["version"]}: {sum(1 for i in v["items"] if i.get("traceId"))}/{len(v["items"])} items '
              f'recorded ({n_err} with errors)')
        errs = v.get("recordErrors") or []
        if errs:
            print(f"\nWARNING: the agent raised an error on {len(errs)} of {len(v['items'])} item(s) while recording, so those\n"
                  "recordings capture the failure. If that was not expected (for example your tools/backend were not\n"
                  "running), fix it and run `dataset record` again. First error:\n"
                  f"  {errs[0]['itemId']}: {errs[0]['error']}", file=sys.stderr)
        return finish(0)

    if a.cmd == "replay":
        args = dict(kv.split("=", 1) for kv in a.set)
        trace = client.get(f"/api/traces/{a.trace_id}")
        spans = trace.get("spans") or []
        ids = {s["spanId"] for s in spans}
        root = next((s for s in spans if not s.get("parentSpanId") or s["parentSpanId"] not in ids), None)
        raw = (root or {}).get("attributes", {}).get("playback.input")
        if raw is None:
            print(f"error: trace {a.trace_id} has no playback.input on its root span, so it can't be replayed "
                  "(set it with pb.run_attributes(...) or span.set_attribute('playback.input', ...))", file=sys.stderr)
            return finish(2)
        try:
            inp = json.loads(raw) if isinstance(raw, str) and raw[:1] in "[{" else raw
        except ValueError:
            inp = raw
        import time as _time
        label = a.label or f"replay-{_time.strftime('%Y%m%d-%H%M%S')}"
        tracing.init(a.server, api_key=a.key, service_name="replay")
        cfg = load_config(a.config, label, args)
        item = {"id": f"trace-{a.trace_id[:8]}", "input": inp, "traceId": a.trace_id}
        ds_name = f"replay:{a.trace_id[:8]}"   # never the real dataset's name: a one-run replay must not become a baseline
        if a.item:
            src, _, item_id = a.item.partition(":")
            found = next((i for i in client.dataset(src)["items"] if i["id"] == item_id), None)
            if found is None:
                print(f"error: item {item_id} is not in dataset {src}", file=sys.stderr)
                return finish(2)
            item = {**found, "traceId": a.trace_id}   # its input and expected outcome, replaying this run's recording
        cfg = {**cfg, "items": [item], "dataset": ds_name, "trials": 1}
        print(f'Replaying trace {a.trace_id[:12]} with "{cfg["name"]}" [{label}]...')
        res = run_experiment(cfg, client=client, label=label, args=args, log=print)
        tracing.shutdown()
        print_summary(res["id"], res["summary"], label)
        t = res["items"][0]["trials"][0]
        st = t.get("replay") or {}
        print(f"\nreplay: {st.get('hits', 0)} served, {len(st.get('misses') or [])} miss(es), {st.get('unused', 0)} unused"
              + (f"  ->  {t['error']}" if t.get("error") else ""))
        _print_links(res.get("links"))
        result.update({"experimentId": res["id"], "replayTraceId": t.get("traceId"), "links": res.get("links") or {},
                       "stats": st, "error": t.get("error")})
        return finish(0)

    if a.cmd == "run":
        if a.json:
            # Machine-readable mode: stdout carries exactly one JSON document; progress and summaries go to stderr.
            json_out = sys.stdout
            with contextlib.redirect_stdout(sys.stderr):
                code = _run(a, client, result, finish, only_list, json_out)
            return code
        return _run(a, client, result, finish, only_list, None)

    p.print_help()
    return 2


def _check(a, client: ServerClient, result: dict, finish) -> int:
    """`playback-eval check`: replay the registered agent's recorded tests; exit 1 when any fails."""
    from . import agents
    from .evals.checks import builtin_checks
    registry = agents.registered_agents()
    name = a.agent or (next(iter(registry)) if len(registry) == 1 else None)
    if name not in registry:
        print(f"error: choose an agent with --agent; registered: {', '.join(registry) or 'none (add @pb.agent and run it once)'}",
              file=sys.stderr)
        return finish(2)
    entry = registry[name]
    versions = entry.get("versions") or {}
    if a.version and a.version not in versions:
        print(f"error: {name} has no version {a.version!r}; it declares: {', '.join(versions) or 'none'}", file=sys.stderr)
        return finish(2)
    version = a.version or next(iter(versions), "current code")
    os.environ.update(versions.get(version) or {})
    os.environ["PLAYBACK_CHECK"] = "1"
    os.chdir(entry["cwd"])
    tracing.init(a.server, api_key=a.key, service_name="record" if a.record else "check")
    fn = agents.load(entry)
    extra = fn.__playback_agent__["scorers"]
    cfg = {"agent": lambda message, run: fn(message), "scorers": [*builtin_checks(), *extra],
           "replay": {"on_miss": "error"}, "concurrency": 4}
    progress = lambda p_: print(f"[progress] {p_['done']}/{p_['total']}", flush=True)  # noqa: E731

    if a.record:
        dataset, _, item_id = a.record.partition(":")
        v = record_dataset({**cfg, "name": name, "dataset": dataset}, client=client, log=print, only=[item_id])
        tracing.shutdown()
        errors = v.get("recordErrors") or []
        result.update({"dataset": dataset, "version": v["version"], "recordErrors": errors})
        print(f"recorded {item_id}" + (f" (the agent raised: {errors[0]['error']})" if errors else ""))
        return finish(1 if errors else 0)

    items, unrecorded, others = [], 0, {}
    for d in client.get("/api/datasets")["datasets"]:
        for i in client.dataset(d["name"])["items"]:
            owner = i.get("agent")
            if owner and owner != name:   # another agent's test says nothing about this one
                others[owner] = others.get(owner, 0) + 1
            elif i.get("traceId"):
                items.append({**i, "id": f"{d['name']}:{i['id']}"})
            else:
                unrecorded += 1   # never run these here: without a recording they would call the live backend
    if unrecorded:
        print(f"{unrecorded} test(s) skipped: they have no recording yet")
    skipped = ", ".join(f"{n} of {owner}" for owner, n in others.items())
    if skipped:
        print(f"not run, they belong to other agents: {skipped}")
    if not items:
        print(f"error: there are no recorded tests for {name} yet. Open one of its runs in the dashboard and save it as a test.",
              file=sys.stderr)
        return finish(2)
    print(f"Checking {name} [{version}] against {len(items)} recorded test(s)...")
    res = run_experiment({**cfg, "name": f"check:{name}", "items": items, "dataset": "tests"}, client=client,
                         label=version, log=print, progress=progress)
    tracing.shutdown()
    failed = [(i["itemId"], [s["reason"] or n for n, s in i["trials"][0]["scores"].items() if not s["pass"]])
              for i in res["items"] if any(not s["pass"] for s in i["trials"][0]["scores"].values())]
    for item_id, reasons in failed:
        print(f"  FAIL {item_id}: {'; '.join(reasons)}")
    print(f"\n{'DO NOT SHIP' if failed else 'SHIP'}: {len(res['items']) - len(failed)}/{len(res['items'])} tests passed")
    result.update({"experimentId": res["id"], "failed": [f[0] for f in failed]})
    return finish(1 if failed else 0)


def _run(a, client: ServerClient, result: dict, finish, only_list, json_out) -> int:
    """`playback-eval run`. With json_out set, the result is written there as JSON (stdout is redirected to stderr).
    """
    args = dict(kv.split("=", 1) for kv in a.set)
    label = a.label or args.get("variant") or args.get("release") or "default"
    tracing.init(a.server, api_key=a.key, service_name="experiment")
    cfg = load_config(a.config, label, args)
    if a.trials:
        cfg["trials"] = a.trials
    judges = [s for s in cfg["scorers"] if hasattr(s, "judge") or s.disabled_reason == "JUDGE_ENABLED is off"]
    for s in judges:
        j = getattr(s, "judge", None)
        print(f"LLM judge {s.name}: " + (j.describe() if j else ("custom" if s.enabled else "off (set JUDGE_ENABLED=true in .env to use it)")))
    disabled = {s.name for s in cfg["scorers"] if not getattr(s, "enabled", True)}
    print(f'Running "{cfg["name"]}" [{label}] on dataset "{cfg.get("dataset") or "inline"}" ({"LIVE" if a.live else "replay"})...')
    res = run_experiment(cfg, client=client, label=label, args=args, live=a.live, strict_replay=a.strict_replay, log=print,
                         only=only_list(a.only),
                         progress=lambda p_: print(f"[progress] {p_['done']}/{p_['total']}", flush=True))
    print_summary(res["id"], res["summary"], label)
    base = find_baseline(client, cfg["name"], res["dataset"]["name"], label, a.baseline, res["id"])
    comparison = None
    if base:
        comparison = compare_experiments(base, {"id": res["id"], "items": res["items"], "summary": res["summary"]})
        print_comparison(comparison)
    else:
        print(f"\n(no baseline{' found for ' + a.baseline if a.baseline else ' given'}; pass --baseline LABEL|exp_id to compare)")
    minimums = dict(cfg.get("thresholds") or {})
    for kv in a.min:
        n, v = kv.split("=", 1)
        minimums[n] = float(v)
    for n in disabled & set(minimums):
        print(f"(threshold for {n} not applied: the scorer is disabled)")
        minimums.pop(n)
    fails = evaluate_gates(res["summary"], comparison, minimums=minimums, fail_on_regression=a.fail_on_regression)
    links = dict(res.get("links") or {})
    if minimums or a.fail_on_regression:
        # Record the gate decision on the server so the dashboard can show "blocked in CI". Best effort: a server
        # without this endpoint (or any error) is ignored, and the exit code below is unaffected.
        try:
            g = client.post(f"/api/experiments/{res['id']}/gate", {
                "baseline": base["id"] if base else None, "passed": not fails, "fails": fails,
                "failOnRegression": a.fail_on_regression, "minimums": minimums})
            links.update((g or {}).get("links") or {})
        except Exception:
            pass
    _print_links(links)
    result.update({"experimentId": res["id"], "baselineId": base["id"] if base else None, "fails": fails,
                   "links": links, "summary": res["summary"]})
    tracing.shutdown()
    if fails:
        print("\nGATE FAILED:\n" + "\n".join(f"  - {f}" for f in fails), file=sys.stderr)
    elif minimums or a.fail_on_regression:
        print("\nGate passed.")
    if json_out is not None:
        print(json.dumps({"id": res["id"], "summary": res["summary"], "comparison": comparison, "fails": fails,
                          "baselineId": base["id"] if base else None, "passed": not fails}, indent=2),
              file=json_out, flush=True)
    return finish(1 if fails else 0)


def entrypoint() -> None:
    """Expose the CLI entry point while converting unexpected errors to exit 2.


    """
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    entrypoint()
