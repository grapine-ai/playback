"""playback server: OTLP/JSON ingest + REST API + dashboard, on the standard library's http.server.

    python -m playback.server            # http://127.0.0.1:4318
    env: PORT, HOST, PLAYBACK_DATA_DIR (default ./data), PLAYBACK_API_KEY (enables auth),
         PLAYBACK_PRICING (model price overrides)

The dashboard HTML is served at / and /index.html; its bundled Inter Tight and JetBrains Mono fonts are served at
/fonts/inter-tight.woff2 and /fonts/jetbrains-mono.woff2.
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import re
import secrets
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from collections.abc import Callable
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit

from .. import agents
from ..compare import compare_experiments, summarize_experiment
from ..fixtures import fixtures_from_spans, tool_fixtures_from_spans
from ..otlp import decode_otlp
from ..stats import quantile
from .datasets import DatasetError, latest, put_dataset, remove_item, summarize_datasets, upsert_items
from .monitors import deliver, run_checks
from .series import RANGES, bucket_series
from .store import Store
from .suggestions import approve, build_suggestions, root_input
from .traces import normalize_span, summarize
from .verdict import build_verdict

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DATA_DIR = os.path.abspath(os.path.join(HERE, "..", "..", "data"))
_FONT_FILES = {
    "inter-tight.woff2": "inter-tight-latin-wght-normal.woff2",
    "jetbrains-mono.woff2": "jetbrains-mono-latin-wght-normal.woff2",
}


_TRACE_SORT_KEYS = {
    "when": lambda s: s["startMs"],
    "duration": lambda s: s["durationMs"],
    "tokens": lambda s: s["inputTokens"] + s["outputTokens"],
    "cost": lambda s: s["costUsd"],
    "spans": lambda s: s["spanCount"],
    "status": lambda s: s["status"],
}
_RANGE_NAMES = (*RANGES, "all")


_LOCAL_PROBE_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _probe_get_status(url: str, timeout: float = 2.0) -> int:
    """GET one URL for the backend probe and return its HTTP status (connection errors raise)."""
    request = urllib.request.Request(url, headers={"accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(65536)  # capped: the probe only needs to know the service answered
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def _backend_probe(url: str, expect: int | None) -> dict:
    """Report whether the service behind a recorded GET call answers today.

    Generic by construction: the dashboard passes the exact URL the agent called in
    this trace (never a hard-coded path, host or port), and the probe only repeats
    that one GET. Loopback-only, so the dashboard cannot be used to probe a network;
    a service that cannot be reached is reported, not raised, so the UI can show a
    red light instead of an error toast.
    """
    parts = urlsplit((url or "").strip())
    if (parts.scheme != "http" or parts.hostname not in _LOCAL_PROBE_HOSTS or parts.username
            or parts.password or len(parts.geturl()) > 2048):
        raise HttpError(400, "backend probe only allows a loopback http URL taken from this trace")
    clean = urlunsplit((parts.scheme, parts.netloc, parts.path or "/", parts.query, ""))
    try:
        status = _probe_get_status(clean)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"status": "down", "url": clean, "error": str(getattr(exc, "reason", exc))}
    return {"status": "up", "url": clean, "httpStatus": status, "expectedStatus": expect,
            "matchesRecorded": None if expect is None else status == expect}


def _parse_ms(query: dict, key: str) -> float | None:
    """Parse an optional epoch-millisecond query value, rejecting non-finite or negative input."""
    raw = query.get(key)
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise HttpError(400, f"invalid {key}: {raw!r} is not a non-negative number of epoch milliseconds")
    if not math.isfinite(value) or value < 0:
        raise HttpError(400, f"invalid {key}: {raw!r} is not a non-negative number of epoch milliseconds")
    return value


def _stats_payload(summaries: list[dict], now_ms: float, alert_count: int, experiment_count: int) -> dict:
    """Build the dashboard stats payload shared by /api/stats and /api/overview."""
    prod = [s for s in summaries if not s.get("experiment") and not s.get("replayed")]
    dur = sorted(s["durationMs"] for s in prod)
    day = now_ms - 864e5
    n = len(prod) or 1
    return {
        "traces": len(prod), "last24h": sum(1 for s in prod if s["startMs"] > day),
        "errorRate": sum(1 for s in prod if s["status"] == "error") / n if prod else 0,
        "degradedRate": sum(1 for s in prod if s["status"] == "degraded") / n if prod else 0,
        "toolErrors": sum(s["toolErrors"] for s in prod),
        "p50Ms": quantile(dur, 0.5) if dur else 0, "p95Ms": quantile(dur, 0.95) if dur else 0,
        "costUsd": sum(s["costUsd"] for s in prod),
        "tokens": sum(s["inputTokens"] + s["outputTokens"] for s in prod),
        "alerts": alert_count, "experiments": experiment_count,
    }


def _latest_comparison(store) -> dict | None:
    """Compare the newest experiment with its gate baseline or matching earlier experiment."""
    exps = store.db["experiments"]
    if len(exps) < 2:
        return None
    candidate, prior = exps[-1], exps[:-1]
    baseline = None
    gate_baseline = (candidate.get("gate") or {}).get("baseline")
    if gate_baseline:
        baseline = next((e for e in prior if e.get("id") == gate_baseline), None)
    if baseline is None:
        baseline = next((e for e in reversed(prior)
                         if e.get("name") == candidate.get("name")
                         and e.get("datasetName") == candidate.get("datasetName")), None)
    if baseline is None:
        return None
    comparison = compare_experiments(baseline, candidate)
    return {"baseline": baseline["id"], "candidate": candidate["id"], "verdict": build_verdict(comparison)}


def _load_fonts() -> dict[str, bytes]:
    """Read the bundled dashboard font files once so requests serve local bytes.

    Returns:
        Mapping from each served font file name to its WOFF2 bytes.

    Raises:
        OSError: If a bundled font file cannot be read.
    """
    fonts: dict[str, bytes] = {}
    for served, disk in _FONT_FILES.items():
        with open(os.path.join(HERE, "fonts", disk), "rb") as f:
            fonts[served] = f.read()
    return fonts


class ExclusiveHTTPServer(ThreadingHTTPServer):
    """A threading HTTP server that refuses to share its port.

    Python's HTTPServer sets SO_REUSEADDR. On Windows that lets a SECOND process bind a port already in use, so starting
    the server twice "works" and requests go to either one. Here the second bind fails with a clear error instead."""
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        """Bind with exclusive address use so two Windows servers cannot share a port."""
        import socket
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class PortInUseError(OSError):
    """Report that another local server already owns the requested port."""


def bind_http_server(host: str, port: int, handler) -> ExclusiveHTTPServer:
    """Create the HTTP listener while preserving a useful occupied-port error.

    Args:
        host: Interface address to bind.
        port: TCP port to bind, or zero to let the operating system choose.
        handler: Request-handler class used by the HTTP server.

    Returns:
        The bound server instance.

    Raises:
        PortInUseError: If the requested nonzero port is already in use.
        OSError: If the listener cannot be created for another socket error.
    """
    try:
        return ExclusiveHTTPServer((host, port), handler)
    except OSError as e:
        in_use = getattr(e, "errno", None) in (48, 98, 10048) or getattr(e, "winerror", None) in (10013, 10048)
        if port and in_use:
            raise PortInUseError(f"port {port} on {host} is already in use (is another server already running?). "
                                 f"Stop it, or choose another port with PORT=<n>.") from None
        raise


class HttpError(Exception):
    """Carry an HTTP status alongside a response-safe error message.

    Args:
        status: HTTP response status code.
        message: Error text returned to the caller.
    """

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class Request:
    """Hold the decoded route inputs for one API handler.

    Attributes:
        params: Captured path parameters from the matched route.
        query: Query-string values, with repeated keys reduced to their last value.
        body: Decoded request body, or None for requests without a body.
    """

    params: list[str]
    query: dict[str, str]
    body: Any


class App:
    """Own server state and route handlers behind one application lock.

    Args:
        data_dir: Directory for persistent state, or None for memory-only operation.
        api_key: Optional key required on API requests.
        quiet: When true, suppress normal startup and alert output.

    Example:
        ```python
        from playback.server import App

        app = App(data_dir=None, api_key=None, quiet=True)
        print(app.all_summaries())
        ```
    """

    def __init__(self, data_dir: str | None, api_key: str | None, quiet: bool = False):
        self.lock = threading.RLock()
        self.store = Store(data_dir, self.lock)
        self.api_key = api_key
        self.log = (lambda *a: None) if quiet else print
        self.summaries: dict[str, dict] = {}
        for tid in self.store.trace_ids():
            self._refresh(tid)
        self.ui_path = os.path.join(HERE, "ui.html")
        self.ui_mtime = os.path.getmtime(self.ui_path)
        with open(self.ui_path, encoding="utf-8") as f:
            self.ui = f.read().encode("utf-8")
        self.fonts = _load_fonts()
        self.jobs: dict[str, dict] = {}
        self.jobs_lock = threading.Lock()
        self.port: int | None = None
        self.host: str | None = None
        self.routes: list[tuple[str, re.Pattern, Callable[[Request], Any]]] = []
        self._register()

    # ---------------------------------------------------------------- helpers
    def _refresh(self, trace_id: str) -> None:
        spans = self.store.spans_of(trace_id)
        if spans:
            self.summaries[trace_id] = summarize(trace_id, spans)

    def ui_html(self) -> bytes:
        """Return the dashboard HTML, reloading it if the file changed on disk.

        UI-only edits then apply on the next browser refresh, with no server restart.

        Returns:
            The page bytes, from memory when the file cannot be read.
        """
        try:
            mtime = os.path.getmtime(self.ui_path)
        except OSError:
            return self.ui
        if mtime != self.ui_mtime:
            with open(self.ui_path, encoding="utf-8") as f:
                self.ui = f.read().encode("utf-8")
            self.ui_mtime = mtime
        return self.ui

    def test_owner(self, item: dict) -> str | None:
        """Name the agent a test belongs to, so one agent is never checked against another's tests.

        Args:
            item: A dataset item mapping.

        Returns:
            The name saved on the item, else its recorded run's agent, or None when neither is known.
        """
        return item.get("agent") or (self.summaries.get(item.get("traceId") or "") or {}).get("agent")

    def with_owners(self, items: list[dict]) -> list[dict]:
        """Fill in each item's owner while its recorded run is still there to read it from.

        Args:
            items: Dataset item mappings.

        Returns:
            Copies with ``agent`` set where it is known; other items unchanged.
        """
        return [{**i, "agent": self.test_owner(i)} if self.test_owner(i) else i for i in items]

    def remove_tests_of(self, name: str, only_saved: bool) -> int:
        """Delete an agent's tests, for starting an example over or removing it.

        Args:
            name: Agent whose tests to delete.
            only_saved: Keep the tests that were not saved from a run.

        Returns:
            How many tests were deleted.
        """
        removed = 0
        for dataset, ds in list(self.store.db["datasets"].items()):
            current = (latest(ds) or {}).get("items", [])
            gone = [i["id"] for i in current
                    if self.test_owner(i) == name and (not only_saved or i.get("source") == "trace")]
            removed += len(gone)
            everything = [i for v in ds["versions"] for i in v["items"]]
            if not only_saved and everything and all(self.test_owner(i) == name for i in everything):
                del self.store.db["datasets"][dataset]   # so the example can create it again from scratch
                continue
            for item_id in gone:
                remove_item(self.store, dataset, item_id)
        return removed

    def remove_checks_of(self, name: str) -> int:
        """Delete an agent's check history, so old results do not outlive its tests.

        Args:
            name: Agent whose checks to delete.

        Returns:
            How many checks were deleted.
        """
        before = len(self.store.db["experiments"])
        self.store.db["experiments"] = [e for e in self.store.db["experiments"] if e.get("name") != f"check:{name}"]
        return before - len(self.store.db["experiments"])

    def all_summaries(self) -> list[dict]:
        """Return current trace rows for dashboard and monitoring consumers.

        Returns:
            The in-memory trace summaries.
        """
        return list(self.summaries.values())

    def check_monitors(self) -> list[dict]:
        """Record and deliver alerts that are new for the current window.

        Returns:
            Newly recorded monitor alerts.
        """
        with self.lock:
            fresh = []
            for a in run_checks(self.all_summaries()):
                prev = next((x for x in reversed(self.store.db["alerts"]) if x["key"] == a["key"]), None)
                if prev and prev["fingerprint"] == a["fingerprint"]:
                    continue  # already reported for this window
                alert = {"id": f"al_{secrets.token_hex(5)}", "ts": time.time() * 1000, **a}
                self.store.db["alerts"].append(alert)
                fresh.append(alert)
            self.store.db["alerts"] = self.store.db["alerts"][-500:]
            if fresh:
                self.store.save()
        deliver(fresh, self.log)
        return fresh

    def route(self, method: str, pattern: str):
        """Register a handler so dispatch can match the API route table.

        Args:
            method: HTTP method accepted by the route.
            pattern: Regular expression for the route path.

        Returns:
            A decorator that registers the route handler.
        """
        def deco(fn):
            self.routes.append((method, re.compile(f"^{pattern}$"), fn))
            return fn
        return deco

    # ---------------------------------------------------------------- local CLI jobs
    # Dashboard Run buttons spawn `python -m playback.cli ...` as a background job on this host
    # (the CLI already supports --result-file for machine-readable results). A job therefore
    # executes the eval config file the caller points at, so creation is refused on a
    # non-loopback bind without an API key; with auth on, dispatch requires the key first.

    def _job_server_url(self) -> str:
        """Return the loopback URL a CLI job should post its results back to."""
        port = self.port or int(os.environ.get("PORT", 4318))
        host = self.host or "127.0.0.1"
        connect = "127.0.0.1" if host in ("", "0.0.0.0", "::", "127.0.0.1", "localhost", "::1") else host
        return f"http://{connect}:{port}"

    def _job_public(self, job: dict) -> dict:
        """Snapshot a job for the API, hiding the process handle and joining its output lines."""
        with self.jobs_lock:
            out = {k: v for k, v in job.items() if k not in ("proc", "result_path", "lines")}
            out["output"] = "\n".join(job["lines"][-200:])
            return out

    @staticmethod
    def _job_only(body: dict) -> str | None:
        """Normalise an optional `only` item filter (string or list) to comma-separated ids."""
        raw = body.get("only")
        if raw is None or raw == "":
            return None
        if isinstance(raw, str):
            parts = [p.strip() for p in raw.replace("\n", ",").split(",")]
        elif isinstance(raw, list):
            parts = [str(p).strip() for p in raw]
        else:
            raise HttpError(400, "only must be a comma-separated string or a list of item ids")
        parts = [p for p in parts if p]
        return ",".join(parts) or None

    @staticmethod
    def _job_args(body: dict) -> dict[str, str]:
        """Normalise `args` (object, "k=v k=v" text, or list of "k=v") to a string mapping."""
        raw = body.get("args")
        if raw is None or raw == "" or raw == {}:
            return {}
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items() if str(k)}
        if isinstance(raw, str):
            tokens = [t for t in re.split(r"[\s,]+", raw.strip()) if t]
        elif isinstance(raw, list):
            tokens = [str(t).strip() for t in raw if str(t).strip()]
        else:
            raise HttpError(400, "args must be an object or key=value pairs")
        out: dict[str, str] = {}
        for tok in tokens:
            if "=" not in tok or tok.startswith("="):
                raise HttpError(400, f"args must be key=value pairs, got {tok!r}")
            key, value = tok.split("=", 1)
            out[key] = value
        return out

    @staticmethod
    def _job_config(body: dict) -> str:
        """Resolve and validate the eval config path, which must be a .py file on this host."""
        raw = str(body.get("config") or "").strip()
        path = os.path.abspath(os.path.expanduser(raw)) if raw else ""
        if not raw or not path.endswith(".py") or not os.path.isfile(path):
            raise HttpError(400, f"eval config not found on this machine: {raw or '(empty)'} "
                                 "(pass the path to a .py file on the server host)")
        return path

    def _check_argv(self, body: dict, result_path: str) -> tuple[str, list[str], str]:
        """Build the check job. Only an agent, version and test name come from the request; what to execute comes from
        the local registry file, so a web request can never choose the code that runs."""
        registry = agents.registered_agents()
        entry = registry.get(str(body.get("agent") or ""))
        if not entry:
            raise HttpError(400, "no such agent is registered on this machine; add @pb.agent and run it once")
        if not os.path.isfile(entry.get("python") or "") or not os.path.isdir(entry.get("cwd") or ""):
            raise HttpError(400, "the registered agent's folder or Python no longer exists; run your agent once again")
        argv = [entry["python"], "-m", "playback.cli", "--server", self._job_server_url(), "--result-file", result_path]
        if self.api_key:
            argv += ["--key", self.api_key]
        argv += ["check", "--agent", entry["name"]]
        version = str(body.get("version") or "")
        if version:
            if version not in (entry.get("versions") or {}):
                raise HttpError(400, "unknown version for this agent")
            argv += ["--version", version]
        record = str(body.get("record") or "")
        if record:
            if ":" not in record or record.startswith("-"):
                raise HttpError(400, "record must be DATASET:ITEM_ID")
            argv += ["--record", record]
        return "check", argv, entry["cwd"]

    def _job_argv(self, body: dict, result_path: str) -> tuple[str, list[str], str]:
        """Build the playback.cli argv for a job kind, validating every field the UI sent."""
        kind = str(body.get("kind") or "")
        if kind == "check":
            return self._check_argv(body, result_path)
        if kind not in ("run", "record", "replay"):
            raise HttpError(400, "job kind must be check, run, record or replay")
        argv = [sys.executable, "-m", "playback.cli", "--server", self._job_server_url(),
                "--result-file", result_path]
        if self.api_key:
            argv += ["--key", self.api_key]
        config = self._job_config(body)
        sets = [x for kv in self._job_args(body).items() for x in ("--set", f"{kv[0]}={kv[1]}")]
        label = str(body.get("label") or "").strip()
        if kind == "run":
            argv += ["run", config]
            if label:
                argv += ["--label", label]
            argv += sets
            trials = body.get("trials")
            if trials not in (None, ""):
                try:
                    n = int(trials)
                except (TypeError, ValueError):
                    raise HttpError(400, f"trials must be a whole number, got {trials!r}") from None
                if isinstance(trials, bool) or n != trials and str(trials) != str(n) or not 1 <= n <= 50:
                    raise HttpError(400, f"trials must be between 1 and 50, got {trials!r}")
                argv += ["--trials", str(n)]
            baseline = str(body.get("baseline") or "").strip()
            if baseline:
                argv += ["--baseline", baseline]
            only = self._job_only(body)
            if only:
                argv += ["--only", only]
            if body.get("live"):
                argv.append("--live")
            if body.get("failOnRegression"):
                argv.append("--fail-on-regression")
        elif kind == "record":
            dataset = str(body.get("dataset") or "").strip()
            if not dataset or "/" in dataset or "\\" in dataset:
                raise HttpError(400, "record needs a dataset name (no slashes)")
            argv += ["dataset", "record", dataset, config]
            only = self._job_only(body)
            if only:
                argv += ["--only", only]
        else:
            trace_id = str(body.get("traceId") or "").strip()
            if trace_id not in self.summaries:
                raise HttpError(404, f"trace not found: {trace_id or '(empty)'}")
            argv += ["replay", trace_id, config]
            if label:
                argv += ["--label", label]
            argv += sets
            item = str(body.get("item") or "").strip()
            if item:
                if ":" not in item:
                    raise HttpError(400, "item must be DATASET:ITEM_ID")
                argv += ["--item", item]
        return kind, argv, os.path.dirname(config)

    def _start_job(self, body: Any) -> dict:
        """Validate a job request, spawn its CLI subprocess in a thread, and return the job."""
        if not isinstance(body, dict):
            raise HttpError(400, "body must be a JSON object")
        host = self.host or "127.0.0.1"
        if not self.api_key and host not in ("127.0.0.1", "localhost", "::1", ""):
            raise HttpError(403, "refusing to run local CLI jobs while bound to a non-loopback "
                                 "address without an API key; set PLAYBACK_API_KEY or bind 127.0.0.1")
        fd, result_path = tempfile.mkstemp(prefix="playback-job-", suffix=".json")
        os.close(fd)
        try:
            kind, argv, cwd = self._job_argv(body, result_path)
        except Exception:
            try:
                os.unlink(result_path)
            except OSError:
                pass
            raise
        display = list(argv)
        display[0] = os.path.basename(display[0])
        for flag, masked in (("--key", "***"), ("--result-file", "<result-file>")):
            if flag in display:
                display[display.index(flag) + 1] = masked
        job = {"id": f"job_{secrets.token_hex(5)}", "kind": kind, "status": "starting",
               "startedAt": time.time() * 1000, "endedAt": None, "exitCode": None, "result": None,
               "command": " ".join(shlex.quote(a) for a in display), "lines": [], "result_path": result_path}
        with self.jobs_lock:
            self.jobs[job["id"]] = job
            finished = [j for j in self.jobs.values() if j["status"] in ("finished", "error")]
            for old in finished[:-20]:
                self.jobs.pop(old["id"], None)
        threading.Thread(target=self._run_job, args=(job, argv, cwd), daemon=True, name=job["id"]).start()
        return {"job": self._job_public(job)}

    def _run_job(self, job: dict, argv: list[str], cwd: str) -> None:
        """Run one CLI job subprocess, capturing its combined output into the job record."""
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                    errors="replace", bufsize=1)
        except Exception as e:
            with self.jobs_lock:
                job["status"] = "error"
                job["result"] = None
                job["lines"].append(f"could not start subprocess: {e}")
                job["endedAt"] = time.time() * 1000
            try:
                os.unlink(job["result_path"])
            except OSError:
                pass
            return
        with self.jobs_lock:
            job["status"] = "running"
            job["proc"] = proc
        for line in proc.stdout:
            with self.jobs_lock:
                job["lines"].append(line.rstrip())
                if len(job["lines"]) > 400:
                    del job["lines"][:100]
        proc.stdout.close()
        code = proc.wait()
        result = self._read_job_result(job)
        with self.jobs_lock:
            job["result"] = result
            job["exitCode"] = code
            job["status"] = "finished"
            job["endedAt"] = time.time() * 1000

    def _read_job_result(self, job: dict) -> Any:
        """Read the CLI --result-file for a finished job, then remove the temp file."""
        result = None
        try:
            with open(job["result_path"], encoding="utf-8") as f:
                result = json.load(f)
        except (OSError, ValueError):
            result = None
        try:
            os.unlink(job["result_path"])
        except OSError:
            pass
        return result

    # ---------------------------------------------------------------- routes
    def _register(self) -> None:
        r, store = self.route, self.store

        @r("POST", "/v1/traces")
        def ingest(req: Request):
            spans = [normalize_span(s) for s in decode_otlp(req.body)]
            for tid in store.upsert_spans(spans):
                self._refresh(tid)
            return {"partialSuccess": {}}

        @r("GET", "/api/health")
        def health(req):
            return {"ok": True, "traces": len(self.summaries)}

        @r("GET", "/api/backend-probe")
        def backend_probe(req):
            raw_expect = req.query.get("expect", "")
            expect = int(raw_expect) if raw_expect.isdigit() and 100 <= int(raw_expect) <= 599 else None
            if raw_expect and expect is None:
                raise HttpError(400, "expect must be an HTTP status code")
            return _backend_probe(req.query.get("url", ""), expect)

        @r("GET", "/api/stats")
        def stats(req):
            summaries = self.all_summaries()
            return _stats_payload(summaries, time.time() * 1000,
                                  len(store.db["alerts"]), len(store.db["experiments"]))

        @r("GET", "/api/overview")
        def overview(req):
            range_name = req.query.get("range", "24h")
            if range_name not in _RANGE_NAMES:
                raise HttpError(400, f"unknown range: {range_name} (allowed: 24h, 7d, 30d, all)")
            summaries = self.all_summaries()
            prod = [s for s in summaries if not s.get("experiment") and not s.get("replayed")]
            now_ms = time.time() * 1000
            alerts = store.db["alerts"]
            return {
                "stats": _stats_payload(summaries, now_ms, len(alerts), len(store.db["experiments"])),
                "range": range_name,
                "series": bucket_series(summaries, range_name, now_ms),
                "latestComparison": _latest_comparison(store),
                "openAlerts": {"count": len(alerts), "latest": list(reversed(alerts))[:3]},
                "latestMs": max((s["startMs"] for s in prod), default=0),
            }

        @r("GET", "/api/pulse")
        def pulse(req):
            since = _parse_ms(req.query, "since")
            since = 0.0 if since is None else since
            prod = [s for s in self.all_summaries() if not s.get("experiment") and not s.get("replayed")]
            if req.query.get("agent"):
                prod = [s for s in prod if s.get("agent") == req.query["agent"]]
            alerts = store.db["alerts"]
            return {
                "newTraces": sum(1 for s in prod if s["startMs"] > since),
                "newAlerts": sum(1 for a in alerts if (a.get("ts") or 0) > since),
                "latestMs": max((s["startMs"] for s in prod), default=0),
            }

        @r("GET", "/api/traces")
        def list_traces(req):
            q = req.query
            sort_key = q.get("sort", "when")
            order = q.get("order", "desc")
            if sort_key not in _TRACE_SORT_KEYS:
                raise HttpError(400, f"unknown sort: {sort_key} (allowed: {', '.join(_TRACE_SORT_KEYS)})")
            if order not in ("asc", "desc"):
                raise HttpError(400, f"unknown order: {order} (allowed: asc, desc)")
            from_ms = _parse_ms(q, "from")
            to_ms = _parse_ms(q, "to")
            limit, offset = min(int(q.get("limit", 50)), 500), int(q.get("offset", 0))
            mode = q.get("experiment", "exclude")  # exclude | include | only
            text, status, agent = q.get("q", "").lower(), q.get("status"), q.get("agent")

            def is_test(s):
                return bool(s.get("experiment") or s.get("replayed"))
            rows = [s for s in self.all_summaries()
                    if mode == "include" or (mode == "only" and is_test(s)) or (mode == "exclude" and not is_test(s))]
            if status:
                rows = [s for s in rows if (s["status"] != "ok" if status == "problem" else s["status"] == status)]
            if agent:
                rows = [s for s in rows if s.get("agent") == agent]
            if text:
                rows = [s for s in rows if any(v and text in str(v).lower() for v in
                        (s["name"], s.get("input"), s.get("output"), s["traceId"], s.get("session"), s.get("user"), s.get("errorMessage")))]
            if from_ms is not None:
                rows = [s for s in rows if s["startMs"] >= from_ms]
            if to_ms is not None:
                rows = [s for s in rows if s["startMs"] <= to_ms]
            rows.sort(key=lambda s: s["traceId"])
            rows.sort(key=_TRACE_SORT_KEYS[sort_key], reverse=order == "desc")
            return {"total": len(rows), "traces": rows[offset:offset + limit]}

        @r("GET", "/api/traces/([0-9a-f]+)")
        def get_trace(req):
            spans = store.spans_of(req.params[0])
            if not spans:
                raise HttpError(404, "trace not found")
            return {"summary": self.summaries.get(req.params[0]), "spans": sorted(spans, key=lambda s: s["startMs"])}

        @r("GET", "/api/traces/([0-9a-f]+)/fixtures")
        def get_fixtures(req):
            spans = store.spans_of(req.params[0])
            if not spans:
                raise HttpError(404, "trace not found")
            return {"fixtures": fixtures_from_spans(spans), "toolFixtures": tool_fixtures_from_spans(spans)}

        # datasets
        @r("GET", "/api/agents")
        def list_agents(req):
            runs = [s.get("agent") for s in self.summaries.values()]
            prod = [s for s in self.summaries.values() if not s.get("experiment") and not s.get("replayed")]
            latest_run: dict[str, float] = {}
            for s in prod:
                if s.get("agent"):
                    latest_run[s["agent"]] = max(s["startMs"], latest_run.get(s["agent"], 0))
            return {"seen": sorted(latest_run, key=lambda n: -latest_run[n]),
                    "unnamed": sum(1 for s in prod if not s.get("agent")), "agents": [{"name": a["name"], "versions": list(a.get("versions") or {}), "guide": a.get("guide"),
                                "runs": runs.count(a["name"])}
                               for a in sorted(agents.registered_agents().values(), key=lambda a: -a.get("updatedAt", 0))]}

        @r("POST", "/api/agents/([^/]+)/reset")
        def reset_example(req):
            name = unquote(req.params[0])
            # Only agents that ship a guide (examples) can be reset; real agents' tests are never bulk-deleted.
            if not (agents.registered_agents().get(name) or {}).get("guide"):
                raise HttpError(404, "no example agent with that name")
            tests, checks = self.remove_tests_of(name, only_saved=True), self.remove_checks_of(name)
            store.save()
            return {"tests": tests, "checks": checks}

        @r("POST", "/api/agents/([^/]+)/remove")
        def remove_example(req):
            name = unquote(req.params[0])
            if not (agents.registered_agents().get(name) or {}).get("guide"):
                raise HttpError(404, "no example agent with that name")
            # Tests first: ownership of older ones is read from the runs deleted below.
            tests, checks = self.remove_tests_of(name, only_saved=False), self.remove_checks_of(name)
            runs = [tid for tid, s in self.summaries.items() if s.get("agent") == name]
            for tid in runs:
                self.summaries.pop(tid, None)
                store.db["spans"].pop(tid, None)
            store.save()
            agents.unregister(name)
            return {"runs": len(runs), "tests": tests, "checks": checks}

        @r("GET", "/api/tests")
        def list_tests(req):
            out = []
            for name, ds in store.db["datasets"].items():
                out += [{**i, "dataset": name, "agent": self.test_owner(i)}
                        for i in (latest(ds) or {}).get("items", [])]
            return {"tests": out}

        @r("GET", "/api/datasets")
        def list_datasets(req):
            return {"datasets": summarize_datasets(store)}

        @r("GET", "/api/datasets/([^/]+)")
        def get_dataset(req):
            name = unquote(req.params[0])
            ds = store.db["datasets"].get(name)
            if not ds:
                raise HttpError(404, "dataset not found")
            if req.query.get("version"):
                v = next((x for x in ds["versions"] if x["version"] == int(req.query["version"])), None)
            else:
                v = latest(ds)
            if not v:
                raise HttpError(404, "version not found")
            return {"name": name, **v, "items": self.with_owners(v["items"]),
                    "versions": [x["version"] for x in ds["versions"]]}

        @r("PUT", "/api/datasets/([^/]+)")
        def put_ds(req):
            if not isinstance((req.body or {}).get("items"), list):
                raise HttpError(400, "body must be {items: [...]}")
            return put_dataset(store, unquote(req.params[0]), self.with_owners(req.body["items"]))

        @r("POST", "/api/datasets/([^/]+)/items")
        def upsert(req):
            if not isinstance((req.body or {}).get("items"), list):
                raise HttpError(400, "body must be {items: [...]}")
            return upsert_items(store, unquote(req.params[0]), req.body["items"])

        @r("DELETE", "/api/datasets/([^/]+)/items/([^/]+)")
        def delete_item(req):
            try:
                return remove_item(store, unquote(req.params[0]), unquote(req.params[1]))
            except DatasetError as e:
                raise HttpError(404, str(e))

        @r("POST", "/api/datasets/([^/]+)/from-trace")
        def from_trace(req):
            body = req.body or {}
            s = self.summaries.get(body.get("traceId", ""))
            if not s:
                raise HttpError(404, "trace not found")
            raw = root_input(store, s["traceId"])
            if raw is None:
                raise HttpError(422, "trace has no playback.input attribute (set it on the root span)")
            item_id = body.get("id") or f"trace-{s['traceId'][:8]}"
            expected = body.get("expected")
            if expected is None:
                # Re-adding a trace that is already a dataset item must not erase its expected
                # outcome; clearing it is an explicit edit on the Datasets page.
                ds = store.db["datasets"].get(unquote(req.params[0]))
                cur = latest(ds) if ds else None
                existing = next((i for i in (cur["items"] if cur else []) if i["id"] == item_id), None)
                if existing and existing.get("expected") is not None:
                    expected = existing["expected"]
            return upsert_items(store, unquote(req.params[0]), [{
                "id": item_id, "input": raw, "expected": expected,
                "traceId": s["traceId"], "source": "trace", "agent": s.get("agent"), "note": str(body.get("name") or "")[:200] or None}])

        # experiments
        @r("POST", "/api/experiments")
        def create_experiment(req):
            b = req.body or {}
            if not b.get("name") or not isinstance(b.get("items"), list) or not isinstance(b.get("scorers"), list):
                raise HttpError(400, "need name, scorers[], items[]")
            exp = {"id": f"exp_{secrets.token_hex(5)}", "createdAt": time.time() * 1000, "name": b["name"],
                   "label": b.get("label") or "default",
                   **{k: b.get(k) for k in ("datasetName", "datasetVersion", "datasetHash", "mode", "trials", "args", "scorers", "items")},
                   "summary": summarize_experiment(b["items"], b["scorers"])}
            store.db["experiments"].append(exp)
            store.save()
            return {"id": exp["id"], "summary": exp["summary"]}

        @r("GET", "/api/experiments")
        def list_experiments(req):
            rows = store.db["experiments"]
            for key in ("name", "label", "datasetName"):
                if req.query.get(key):
                    rows = [e for e in rows if e.get(key) == req.query[key]]
            full = bool(req.query.get("full"))
            return {"experiments": [e if full else {k: v for k, v in e.items() if k != "items"} for e in reversed(rows)]}

        @r("GET", "/api/experiments/(exp_[a-z0-9]+)")
        def get_experiment(req):
            e = next((x for x in store.db["experiments"] if x["id"] == req.params[0]), None)
            if not e:
                raise HttpError(404, "experiment not found")
            return e

        @r("POST", "/api/experiments/(exp_[a-z0-9]+)/gate")
        def set_gate(req):
            e = next((x for x in store.db["experiments"] if x["id"] == req.params[0]), None)
            if not e:
                raise HttpError(404, "experiment not found")
            b = req.body if isinstance(req.body, dict) else {}
            fails = [str(f) for f in (b.get("fails") or [])][:50]
            e["gate"] = {"baseline": b.get("baseline"), "passed": bool(b.get("passed", not fails)), "fails": fails,
                         "failOnRegression": bool(b.get("failOnRegression")), "minimums": b.get("minimums") or {},
                         "at": time.time() * 1000}
            store.save()
            return {"ok": True, "gate": e["gate"]}

        @r("GET", "/api/compare")
        def compare(req):
            find = lambda i: next((x for x in store.db["experiments"] if x["id"] == i), None)  # noqa: E731
            a, b = find(req.query.get("a")), find(req.query.get("b"))
            if not a or not b:
                raise HttpError(404, "experiment not found")
            result = compare_experiments(a, b)
            return {**result, "verdict": build_verdict(result)}

        # monitors / suggestions
        @r("GET", "/api/alerts")
        def alerts(req):
            return {"alerts": list(reversed(store.db["alerts"]))}

        @r("POST", "/api/monitors/check")
        def check(req):
            return {"new": self.check_monitors()}

        @r("GET", "/api/suggestions")
        def suggestions(req):
            return {"suggestions": build_suggestions(store, self.all_summaries())}

        @r("POST", "/api/suggestions/([^/]+)/(approve|dismiss)")
        def act(req):
            sid = unquote(req.params[0])
            sug = next((s for s in build_suggestions(store, self.all_summaries()) if s["id"] == sid), None)
            if not sug:
                raise HttpError(404, "suggestion not found")
            if req.params[1] == "dismiss":
                store.db["suggestionState"][sid] = "dismissed"
                store.save()
                return {"ok": True}
            return approve(store, sug)

        # local CLI jobs: dashboard Run buttons (run / record / replay on this host)
        @r("POST", "/api/jobs")
        def start_job(req):
            return self._start_job(req.body or {})

        @r("GET", "/api/jobs/([^/]+)")
        def get_job(req):
            with self.jobs_lock:
                job = self.jobs.get(req.params[0])
            if not job:
                raise HttpError(404, "job not found")
            return {"job": self._job_public(job)}

    # ---------------------------------------------------------------- dispatch
    def authed(self, headers) -> bool:
        """Check request credentials before dispatching protected API routes.

        The key is read from headers only (`x-playback-key` or `Authorization: Bearer`);
        a `?key=` query parameter is not accepted, since URLs leak into logs and history.

        Args:
            headers: Request headers used to find an API key.

        Returns:
            True when auth is disabled or the supplied key matches.
        """
        if not self.api_key:
            return True
        auth = headers.get("authorization") or ""
        given = headers.get("x-playback-key") or (auth[7:] if auth.lower().startswith("bearer ") else None)
        return given == self.api_key

    def dispatch(self, method: str, path: str, query: dict, headers, read_body: Callable[[], Any]) -> tuple[int, Any]:
        """Authenticate and route one API request under the application lock.

        Args:
            method: HTTP method for the request.
            path: URL path without the query string.
            query: Decoded query-string values.
            headers: Request headers.
            read_body: Callable that decodes the request body when needed.

        Returns:
            The HTTP status and response payload for the matched route.

        Raises:
            HttpError: If authentication fails or no route matches.
        """
        if not self.authed(headers):
            raise HttpError(401, "missing or invalid x-playback-key")
        for m, pattern, handler in self.routes:
            match = pattern.match(path) if m == method else None
            if not match:
                continue
            body = None if method == "GET" else read_body()
            with self.lock:
                return 200, handler(Request(list(match.groups()), query, body))
        raise HttpError(404, f"no route for {method} {path}")


def _make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # keep the console quiet
            pass

        def _send(self, status: int, payload: Any, ctype: str = "application/json", extra_headers: dict | None = None) -> None:
            data = payload if isinstance(payload, bytes) else json.dumps(payload, default=str).encode()
            self.send_response(status)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(data)))
            self.send_header("access-control-allow-origin", "*")
            self.send_header("access-control-allow-headers", "*")
            self.send_header("access-control-allow-methods", "*")
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _read_body(self):
            n = int(self.headers.get("content-length") or 0)
            if n > 100_000_000:
                raise HttpError(413, "body too large")
            raw = self.rfile.read(n) if n else b""
            try:
                if (self.headers.get("content-encoding") or "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode("utf-8")) if raw else None
            except (OSError, ValueError) as e:
                raise HttpError(400, f"invalid body: {e}")

        def _handle(self) -> None:
            parts = urlsplit(self.path)
            query = {k: v[-1] for k, v in parse_qs(parts.query).items()}
            method = "GET" if self.command == "HEAD" else self.command
            try:
                if method == "OPTIONS":
                    return self._send(204, b"")
                if method == "GET" and parts.path in ("/", "/index.html"):
                    return self._send(200, app.ui_html(), "text/html; charset=utf-8", {"Cache-Control": "no-store"})
                if method == "GET" and parts.path == "/favicon.ico":
                    return self._send(204, b"", "image/x-icon")
                if method == "GET" and parts.path.startswith("/fonts/"):
                    font = app.fonts.get(parts.path[len("/fonts/"):])
                    if font is None:
                        raise HttpError(404, f"no route for GET {parts.path}")
                    return self._send(200, font, "font/woff2")
                status, payload = app.dispatch(method, parts.path, query, self.headers, self._read_body)
                self._send(status, payload)
            except HttpError as e:
                self._send(e.status, {"error": str(e)})
            except DatasetError as e:
                self._send(400, {"error": str(e)})
            except Exception as e:  # pragma: no cover - unexpected
                print("[server]", repr(e), file=sys.stderr)
                self._send(500, {"error": str(e)})

        do_GET = do_POST = do_PUT = do_DELETE = do_OPTIONS = do_HEAD = _handle

    return Handler


class ServerHandle:
    """Control a running server and expose its store and listening URL.

    Args:
        app: Application instance served by the listener.
        httpd: Bound HTTP server to run in the background.
        monitor_interval: Delay between monitor checks, or zero to disable them.

    Example:
        ```python
        from playback.server import start_server

        server = start_server(port=0, data_dir=None, quiet=True)
        try:
            print(server.url)
        finally:
            server.close()
        ```
    """

    def __init__(self, app: App, httpd: ThreadingHTTPServer, monitor_interval: float):
        self.app = app
        self.store = app.store
        self.httpd = httpd
        host, port = httpd.server_address[:2]
        self.url = f"http://{host}:{port}"
        self._stop = threading.Event()
        self._thread = threading.Thread(target=httpd.serve_forever, name="playback-server", daemon=True)
        self._thread.start()
        self._monitor = None
        if monitor_interval:
            self._monitor = threading.Thread(target=self._monitor_loop, args=(monitor_interval,), daemon=True)
            self._monitor.start()

    def _monitor_loop(self, interval: float) -> None:
        while not self._stop.wait(interval):
            try:
                self.app.check_monitors()
            except Exception as e:  # pragma: no cover
                print("[monitors]", e, file=sys.stderr)

    def check_monitors(self) -> list[dict]:
        """Run one monitor pass through the application.

        Returns:
            New monitor alerts recorded by the application.
        """
        return self.app.check_monitors()

    def close(self) -> None:
        """Stop background threads and flush the final store snapshot."""
        self._stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.store.close()


def start_server(*, port: int | None = None, host: str | None = None, data_dir: str | None = "default",
                 api_key: str | None = None, monitor_interval: float = 60.0, quiet: bool = False) -> ServerHandle:
    """Start a local server so traces and dashboard data stay on the user's machine.

    Args:
        port: TCP port to bind, or None to use the configured default.
        host: Interface address, or None to use the configured default.
        data_dir: Snapshot directory, ``"default"`` for the configured path, or None for memory only.
        api_key: Optional API key, or None to use the configured key.
        monitor_interval: Seconds between monitor checks; zero disables the monitor thread.
        quiet: Suppress normal startup and alert output when true.

    Returns:
        A handle for accessing and stopping the running server.

    Raises:
        PortInUseError: If the selected port is already in use.

    Example:
        ```python
        from playback.server import start_server

        server = start_server(port=0, data_dir=None, quiet=True)
        server.close()
        ```
    """
    port = int(os.environ.get("PORT", 4318)) if port is None else port
    host = host or os.environ.get("HOST", "127.0.0.1")
    if data_dir == "default":
        data_dir = os.environ.get("PLAYBACK_DATA_DIR") or DEFAULT_DATA_DIR
    api_key = api_key if api_key is not None else os.environ.get("PLAYBACK_API_KEY")
    app = App(data_dir, api_key, quiet)
    httpd = bind_http_server(host, port, _make_handler(app))
    app.port, app.host = httpd.server_address[1], host
    handle = ServerHandle(app, httpd, monitor_interval)
    if not quiet:
        print(f"playback server listening on {handle.url}  (data: {data_dir or 'memory only'}, auth {'ON' if api_key else 'OFF'})")
    return handle


def build_parser() -> argparse.ArgumentParser:
    """Build the playback-server argument parser without side effects.

    Returns:
        Parser for the playback-server command.
    """
    ap = argparse.ArgumentParser(
        prog="playback-server",
        description="playback local-mode server: OTLP/JSON trace ingest, REST API and dashboard in one process.",
        epilog="Each option falls back to an environment variable (shown in brackets), then to .env in the current folder.")
    ap.add_argument("--host", default=None, help="address to listen on [HOST, default 127.0.0.1; 0.0.0.0 for other machines]")
    ap.add_argument("--port", type=int, default=None, help="port, 0 picks a free one [PORT, default 4318]")
    ap.add_argument("--data-dir", default="default", help="where db.json is kept [PLAYBACK_DATA_DIR, default ./data]")
    ap.add_argument("--memory", action="store_true", help="keep everything in memory only (nothing written to disk)")
    ap.add_argument("--key", default=None, help="require this API key on every request [PLAYBACK_API_KEY]")
    ap.add_argument("--quiet", action="store_true", help="print nothing but errors")
    return ap


def main(argv: list[str] | None = None) -> None:
    """Run the server CLI after loading local environment settings.

    Args:
        argv: Optional argument list for embedding and tests; None uses process arguments.
    """
    from ..env import load_env
    a = build_parser().parse_args(argv)
    env_file = load_env()   # .env in the current folder (or $PLAYBACK_ENV_FILE); real environment variables win
    if env_file:
        print(f"settings loaded from {env_file}")
    try:
        handle = start_server(port=a.port, host=a.host, data_dir=None if a.memory else a.data_dir,
                              api_key=a.key, quiet=a.quiet)
    except PortInUseError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    done = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: done.set())
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: done.set())
    try:
        while not done.wait(0.5):
            pass
    finally:
        handle.close()


if __name__ == "__main__":
    main()
