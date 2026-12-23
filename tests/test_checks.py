"""Register an agent with @pb.agent, save a test from a run, and check a change against it."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from playback import agents
from playback.evals.checks import builtin_checks, step_names
from playback.evals.scorers import ScoreContext
from playback.server import start_server

ROOT = Path(__file__).resolve().parents[1]

AGENT = '''
import json, os, sys
import playback as pb

@pb.recorded_tool("lookup")
def lookup(key):
    return {"price": 5}

@pb.recorded_tool("charge")
def charge(amount):
    return {"ok": True}

@pb.agent(name="shop", versions={"good": {"MODE": "good"}, "bad": {"MODE": "bad"}})
def handle(message):
    price = lookup("x")["price"]
    if os.environ.get("MODE", "good") == "good":
        charge(price)
    pb.active_span().set_attribute("playback.expected", json.dumps({"total": price}))
    return "charged " + str(price)

if __name__ == "__main__":
    pb.init(sys.argv[1], service_name="shop", flush_interval=0.1)
    handle("buy it")
    pb.shutdown()
'''


def span(sid, parent, name, attrs, start):
    return {"spanId": sid, "parentSpanId": parent, "name": name, "attributes": attrs, "startMs": start,
            "endMs": start + 1, "status": {"code": "ok"}}


class BuiltinChecks(unittest.TestCase):
    def run_checks(self, expected, output="done"):
        spans = [span("r", None, "run", {"playback.expected": '{"total": 5}'}, 0),
                 span("t", "r", "tool charge", {"gen_ai.tool.name": "charge"}, 1),
                 span("h", "t", "HTTP", {"http.request.method": "POST", "url.full": "http://x/pay"}, 2),
                 span("o", "r", "HTTP", {"http.request.method": "GET", "url.full": "http://x/stock?a=1"}, 3)]
        ctx = ScoreContext(input="i", expected=expected, output=output, error=None, latency_ms=1, spans=spans)
        return {c.name: c(ctx) for c in builtin_checks()}, spans

    def test_step_names_skip_http_inside_tools(self):
        self.assertEqual(step_names(self.run_checks(None)[1]), ["charge", "GET /stock"])

    def test_rules(self):
        got, _ = self.run_checks({"steps": [{"name": "charge", "rule": "must_not"}, {"name": "refund", "rule": "must"}],
                                  "total": 6, "reply_contains": "DONE"})
        self.assertFalse(got["steps"]["pass"])
        self.assertIn("must not", got["steps"]["reason"])
        self.assertIn("never did refund", got["steps"]["reason"])
        self.assertFalse(got["result"]["pass"])
        self.assertTrue(got["reply"]["pass"])

    def test_nothing_expected_only_checks_errors(self):
        got, _ = self.run_checks(None)
        self.assertEqual([n for n, r in got.items() if r is not None], ["no_errors"])


class CompiledAgents(unittest.TestCase):
    """A compiled (Cython) function has no source file that ``inspect`` can find."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old = os.environ.get("PLAYBACK_HOME")
        os.environ["PLAYBACK_HOME"] = tmp.name
        self.addCleanup(lambda: os.environ.__setitem__("PLAYBACK_HOME", old) if old
                        else os.environ.pop("PLAYBACK_HOME", None))

    def compiled(self, module):
        class Function:
            def __call__(self, message):
                return message

        fn = Function()
        fn.__name__ = fn.__qualname__ = "handle"
        fn.__module__ = module
        return agents.agent(fn, name="compiled", trace=False)

    def test_it_is_registered_from_its_module(self):
        self.assertEqual(self.compiled(__name__)("hi"), "hi")
        self.assertEqual(agents.registered_agents()["compiled"]["file"], os.path.abspath(__file__))

    def test_without_a_module_file_the_call_still_works(self):
        self.assertEqual(self.compiled("builtins")("hi"), "hi")
        self.assertEqual(agents.registered_agents(), {})


class CheckMyChange(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {**os.environ, "PLAYBACK_HOME": self.tmp.name, "PYTHONPATH": str(ROOT)}
        self.env.pop("MODE", None)
        self.old_home = os.environ.get("PLAYBACK_HOME")
        os.environ["PLAYBACK_HOME"] = self.tmp.name
        self.addCleanup(lambda: os.environ.__setitem__("PLAYBACK_HOME", self.old_home) if self.old_home
                        else os.environ.pop("PLAYBACK_HOME", None))
        self.srv = start_server(port=0, data_dir=None, quiet=True, monitor_interval=0)
        self.addCleanup(self.srv.close)
        self.agent_file = Path(self.tmp.name) / "shop_agent.py"
        self.agent_file.write_text(AGENT, encoding="utf-8")

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.srv.url + path, method=method, headers={"content-type": "application/json"},
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def job(self, body):
        status, payload = self.call("POST", "/api/jobs", body)
        self.assertEqual(status, 200, payload)
        for _ in range(1200):
            job = self.call("GET", f"/api/jobs/{payload['job']['id']}")[1]["job"]
            if job["status"] in ("finished", "error"):
                return job
            time.sleep(0.1)
        self.fail("job did not finish")

    def test_save_a_run_then_check_both_versions(self):
        subprocess.run([sys.executable, str(self.agent_file), self.srv.url], env=self.env, cwd=self.tmp.name, check=True, timeout=180)
        self.assertIn("shop", agents.registered_agents())
        listed = self.call("GET", "/api/agents")[1]["agents"]
        self.assertEqual((listed[0]["name"], listed[0]["versions"]), ("shop", ["good", "bad"]))
        self.assertNotIn("file", listed[0])
        self.assertEqual(listed[0]["runs"], 1)

        trace = self.call("GET", "/api/traces")[1]["traces"][0]
        expected = {"total": 5, "steps": [{"name": "charge", "rule": "must"}]}
        status, payload = self.call("POST", "/api/datasets/regressions/from-trace",
                                    {"traceId": trace["traceId"], "expected": expected, "name": "buy charges once"})
        self.assertEqual(status, 200, payload)
        saved = self.call("GET", "/api/tests")[1]["tests"][0]
        self.assertEqual((saved["note"], saved["agent"]), ("buy charges once", "shop"))

        before = Path(agents.registry_path()).read_text(encoding="utf-8")
        good = self.job({"kind": "check", "agent": "shop", "version": "good"})
        self.assertEqual(good["exitCode"], 0, good["output"])
        bad = self.job({"kind": "check", "agent": "shop", "version": "bad"})
        self.assertEqual(bad["exitCode"], 1, bad["output"])
        self.assertIn("never did charge", bad["output"])
        self.assertEqual(Path(agents.registry_path()).read_text(encoding="utf-8"), before)
        self.assertTrue(bad["result"]["experimentId"])

    def test_reset_is_only_for_example_agents(self):
        agents.registry_path()
        status, payload = self.call("POST", "/api/agents/nope/reset", {})
        self.assertEqual(status, 404, payload)

    def test_check_job_only_runs_registered_agents(self):
        for body in ({"kind": "check", "agent": "nope"}, {"kind": "check"}):
            status, payload = self.call("POST", "/api/jobs", body)
            self.assertEqual(status, 400, payload)


if __name__ == "__main__":
    unittest.main()
