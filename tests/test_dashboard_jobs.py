"""Dashboard local CLI jobs + trace-to-dataset expected handling.

The dashboard Run buttons spawn ``python -m playback.cli run|record|replay`` on the
server host. These tests drive that endpoint end to end with a tiny offline eval
config, and pin the rule that re-adding a trace to a dataset never erases an
expected outcome that was already set.
"""
from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

from playback.otlp import encode_spans
from playback.server import start_server

ROOT = Path(__file__).resolve().parents[1]
TRACE_ID = "5d74b29640dbb0bdde4bc916c7f23196"

EVAL_CONFIG = '''
from playback.evals import no_errors, scorer


@scorer("contains_hi")
def contains_hi(ctx):
    """Pass when the agent greeting contains the expected letter text."""
    return "hi" in (ctx.output or "")


def config(ctx):
    """Tiny offline agent used by the dashboard job tests."""
    return {
        "name": "tiny",
        "dataset": ctx.args.get("dataset", "tiny-ds"),
        "agent": lambda message, run: "hi " + str(message),
        "scorers": [contains_hi, no_errors()],
    }
'''


def _http(url, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method,
                                       headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw.decode("utf-8", "replace")
        return exc.code, payload
    finally:
        if "exc" in locals():
            exc.close()


class _FakeShop(BaseHTTPRequestHandler):
    """Tiny backend for the probe test: 200 for any path except /missing (404)."""

    def do_GET(self):  # noqa: N802 - http.server naming
        if self.path.startswith("/missing"):
            payload, status = {"error": "nope"}, 404
        else:
            payload, status = {"ok": True}, 200
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # keep test output clean
        pass


class DashboardJobs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._old_pythonpath = os.environ.get("PYTHONPATH")
        root = str(ROOT)
        os.environ["PYTHONPATH"] = root if not cls._old_pythonpath else root + os.pathsep + cls._old_pythonpath
        cls.srv = start_server(port=0, data_dir=None, quiet=True, monitor_interval=0)
        cls._tmp = tempfile.TemporaryDirectory()
        cls.config_path = os.path.join(cls._tmp.name, "eval_config.py")
        Path(cls.config_path).write_text(EVAL_CONFIG, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()
        cls._tmp.cleanup()
        if cls._old_pythonpath is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = cls._old_pythonpath

    def setUp(self):
        self.srv.app.summaries.clear()
        self.srv.app.jobs.clear()
        self.srv.store.db.clear()
        self.srv.store.db.update({
            "spans": {}, "datasets": {}, "experiments": [], "alerts": [], "suggestionState": {},
        })

    def call(self, method, path, body=None):
        return _http(self.srv.url + path, method, body)

    def wait_job(self, job_id, timeout=60.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            status, payload = self.call("GET", f"/api/jobs/{job_id}")
            self.assertEqual(status, 200, payload)
            job = payload["job"]
            if job["status"] in ("finished", "error"):
                return job
            time.sleep(0.25)
        self.fail(f"job {job_id} did not finish within {timeout}s")

    def test_job_validation(self):
        status, payload = self.call("POST", "/api/jobs", {"kind": "bogus", "config": self.config_path})
        self.assertEqual(status, 400, payload)
        status, payload = self.call("POST", "/api/jobs", {"kind": "run", "config": "/nope/missing.py"})
        self.assertEqual(status, 400, payload)
        self.assertIn("eval config not found", payload["error"])
        status, _ = self.call("GET", "/api/jobs/job_missing")
        self.assertEqual(status, 404)

    def test_run_job_creates_experiment(self):
        status, _ = self.call("PUT", "/api/datasets/tiny-ds",
                              {"items": [{"id": "i1", "input": "bob", "expected": {"letter": "hi"}}]})
        self.assertEqual(status, 200)
        status, payload = self.call("POST", "/api/jobs",
                                    {"kind": "run", "config": self.config_path, "label": "v1"})
        self.assertEqual(status, 200, payload)
        job = self.wait_job(payload["job"]["id"])
        self.assertEqual(job["status"], "finished", job.get("output"))
        self.assertEqual(job["exitCode"], 0, job.get("output"))
        experiment_id = (job.get("result") or {}).get("experimentId")
        self.assertTrue(experiment_id, job)
        status, experiment = self.call("GET", f"/api/experiments/{experiment_id}")
        self.assertEqual(status, 200, experiment)
        self.assertEqual(experiment["summary"]["scorers"]["contains_hi"]["rate"], 1.0)

    def test_record_job_attaches_trace(self):
        status, _ = self.call("PUT", "/api/datasets/rec-ds", {"items": [{"id": "r1", "input": "bob"}]})
        self.assertEqual(status, 200)
        status, payload = self.call("POST", "/api/jobs",
                                    {"kind": "record", "dataset": "rec-ds", "config": self.config_path})
        self.assertEqual(status, 200, payload)
        job = self.wait_job(payload["job"]["id"])
        self.assertEqual(job["status"], "finished", job.get("output"))
        self.assertEqual(job["exitCode"], 0, job.get("output"))
        status, dataset = self.call("GET", "/api/datasets/rec-ds")
        self.assertEqual(status, 200, dataset)
        self.assertTrue(dataset["items"][0].get("traceId"), dataset["items"])

    def test_backend_probe_up_down_and_validation(self):
        """The guided panel probe reports up/down/not-found and refuses non-loopback bases."""
        fake = ThreadingHTTPServer(("127.0.0.1", 0), _FakeShop)
        port = fake.server_address[1]
        thread = threading.Thread(target=fake.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            # The probe is generic: it repeats whatever loopback URL the caller passes
            # (in the UI, the exact GET URL recorded in the trace), on any host/port/path.
            status, payload = self.call("GET", f"/api/backend-probe?url={quote(base + '/some/path?x=1')}&expect=200")
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["status"], "up")
            self.assertEqual(payload["httpStatus"], 200)
            self.assertTrue(payload["matchesRecorded"])

            status, payload = self.call("GET", f"/api/backend-probe?url={base}/missing&expect=200")
            self.assertEqual((status, payload["status"], payload["httpStatus"]), (200, "up", 404))
            self.assertFalse(payload["matchesRecorded"])
        finally:
            fake.shutdown()
            fake.server_close()

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
        sock.close()
        status, payload = self.call("GET", f"/api/backend-probe?url=http://127.0.0.1:{dead_port}/anything")
        self.assertEqual((status, payload["status"]), (200, "down"))

        status, payload = self.call("GET", "/api/backend-probe?url=http://example.com/anything")
        self.assertEqual(status, 400, payload)
        status, payload = self.call("GET", "/api/backend-probe?url=http://user:secret@127.0.0.1:4100/anything")
        self.assertEqual(status, 400, payload)
        status, payload = self.call("GET", "/api/backend-probe")
        self.assertEqual(status, 400, payload)
        status, payload = self.call("GET", f"/api/backend-probe?url=http://127.0.0.1:{port}/x&expect=abc")
        self.assertEqual(status, 400, payload)

    def test_from_trace_readd_preserves_expected(self):
        span = {
            "traceId": TRACE_ID, "spanId": "root", "parentSpanId": None, "name": "agent.run",
            "kind": "internal", "startMs": 1000.0, "endMs": 1100.0,
            "attributes": {"playback.input": "broken shorts", "refund_desk.decision": "escalated_payment_failed",
                           "refund_desk.amount_usd": 42.0},
            "events": [], "status": {"code": "ok", "message": ""},
        }
        status, payload = self.call("POST", "/v1/traces", encode_spans([span], "test-svc"))
        self.assertEqual(status, 200, payload)
        expected = {"decision": "escalated_payment_failed", "refund_amount_usd": 42.0}
        status, _ = self.call("POST", "/api/datasets/regressions/from-trace",
                              {"traceId": TRACE_ID, "expected": expected})
        self.assertEqual(status, 200)
        # Re-adding with no expected must not erase the one already set.
        status, payload = self.call("POST", "/api/datasets/regressions/from-trace", {"traceId": TRACE_ID})
        self.assertEqual(status, 200, payload)
        status, dataset = self.call("GET", "/api/datasets/regressions")
        self.assertEqual(status, 200, dataset)
        self.assertEqual(dataset["items"][0]["expected"], expected)

    def _ingest(self, trace_id, agent, message):
        span = {"traceId": trace_id, "spanId": "root", "parentSpanId": None, "name": agent, "kind": "internal",
                "startMs": 1000.0, "endMs": 1100.0, "attributes": {"playback.input": message, "gen_ai.agent.name": agent},
                "events": [], "status": {"code": "ok", "message": ""}}
        status, payload = self.call("POST", "/v1/traces", encode_spans([span], "test-svc"))
        self.assertEqual(status, 200, payload)

    def _two_agents(self):
        """One example agent with a seeded and a saved test, and one agent of the user's own."""
        self._ingest("a" * 32, "example", "seeded")
        self._ingest("b" * 32, "example", "saved")
        self._ingest("c" * 32, "mine", "hello")
        self.call("PUT", "/api/datasets/starter", {"items": [{"id": "s1", "input": "seeded", "traceId": "a" * 32}]})
        for trace_id in ("b" * 32, "c" * 32):
            self.call("POST", "/api/datasets/regressions/from-trace", {"traceId": trace_id})

    def test_tests_carry_the_agent_they_belong_to(self):
        self._two_agents()
        _, starter = self.call("GET", "/api/datasets/starter")
        _, saved = self.call("GET", "/api/datasets/regressions")
        self.assertEqual([i["agent"] for i in starter["items"]], ["example"])
        self.assertEqual([i["agent"] for i in saved["items"]], ["example", "mine"])
        self.srv.app.summaries.clear()   # the saved name must outlive the recorded run
        _, listed = self.call("GET", "/api/tests")
        self.assertEqual(sorted(t["agent"] for t in listed["tests"]), ["example", "example", "mine"])

    def test_remove_example_deletes_only_the_example(self):
        self._two_agents()
        registry = {"example": {"guide": {"title": "t", "steps": []}}, "mine": {"guide": None}}
        old_home = os.environ.get("PLAYBACK_HOME")
        os.environ["PLAYBACK_HOME"] = home = tempfile.mkdtemp(dir=self._tmp.name)
        try:
            Path(home, "agents.json").write_text(json.dumps(registry), encoding="utf-8")
            status, _ = self.call("POST", "/api/agents/mine/remove", {})
            self.assertEqual(status, 404)
            status, removed = self.call("POST", "/api/agents/example/remove", {})
            self.assertEqual((status, removed), (200, {"runs": 2, "tests": 2, "checks": 0}))
            self.assertEqual(list(json.loads(Path(home, "agents.json").read_text(encoding="utf-8"))), ["mine"])
        finally:
            if old_home is None:
                os.environ.pop("PLAYBACK_HOME", None)
            else:
                os.environ["PLAYBACK_HOME"] = old_home
        _, listed = self.call("GET", "/api/tests")
        self.assertEqual([t["agent"] for t in listed["tests"]], ["mine"])
        self.assertEqual(list(self.srv.store.db["datasets"]), ["regressions"])
        self.assertEqual(list(self.srv.app.summaries), ["c" * 32])

    def test_dashboard_ui_offers_runs_tests_and_checks(self):
        with urllib.request.urlopen(self.srv.url + "/", timeout=15) as response:
            html = response.read().decode("utf-8")
        for needle in ('href="#/traces"', 'href="#/tests"', 'href="#/checks"', 'href="https://docs.getplayback.dev"',
                       "Check my change", "Make it a test", "Save test", "function cmd(text)",
                       "playback_examples.refund_desk.guided --shop-port 4100",
                       "playback_examples.order_status.guided --shop-port 4101", "Start over", "Show example guide", "Remove example", 'id="agent-select"'):
            with self.subTest(needle=needle):
                self.assertIn(needle, html)
        for removed in ('href="#/overview"', 'href="#/experiments"', 'href="#/datasets"', 'href="#/alerts"',
                        "Fix this failure (guided)", "eval_config.py"):
            with self.subTest(removed=removed):
                self.assertNotIn(removed, html)

    def test_dashboard_ui_is_plain_and_generic(self):
        with urllib.request.urlopen(self.srv.url + "/", timeout=15) as response:
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            html = response.read().decode("utf-8")
        self.assertNotIn("\u2014", html)
        self.assertNotIn("\u2013", html)
        self.assertNotIn("What this screen is for", html)
        self.assertIn("button { cursor:pointer; background:var(--raise); border:1px solid var(--dim)", html)
        # Touching ui.html must make the running server reload it (no restart needed).
        ui_path = ROOT / "playback" / "server" / "ui.html"
        st = ui_path.stat()
        try:
            os.utime(ui_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
            with urllib.request.urlopen(self.srv.url + "/", timeout=15) as response:
                self.assertEqual(response.status, 200)
                self.assertIn("Check my change", response.read().decode("utf-8"))
        finally:
            os.utime(ui_path, ns=(st.st_atime_ns, st.st_mtime_ns))
        # No screen knows about any particular agent; an agent declares its own expected result.
        self.assertIn("playback.expected", html)
        self.assertIn("/(^|[._-])decision$/", html)
        rest = html.replace("guided --shop-port 4100", "")   # the first-run commands name their ports
        for example_only in ("refund_desk.decision", "refund_desk.amount", "RefundDesk", "refund-desk-golden",
                             "shop_backend", "4100"):
            with self.subTest(example_only=example_only):
                self.assertNotIn(example_only, rest)


if __name__ == "__main__":
    unittest.main()
