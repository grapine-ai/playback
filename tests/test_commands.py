"""The two commands in pyproject.toml exist and behave: playback-eval and playback-server."""
from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

from playback.compare import compare_experiments, summarize_experiment
from playback.server import start_server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CONFIG = textwrap.dedent('''
    from playback.evals import scorer

    @scorer("correct")
    def correct(ctx):
        return {"pass": ctx.output == ctx.expected}

    @scorer("only_for_b")
    def only_for_b(ctx):
        return None if ctx.input != 2 else {"pass": True}

    def agent(inp, ctx):
        return inp * 2 if ctx.label != "broken" else 0

    CONFIG = {"name": "cmd-test", "agent": agent, "scorers": [correct, only_for_b],
              "items": [{"id": "a", "input": 1, "expected": 2}, {"id": "b", "input": 2, "expected": 4}]}
''')


def _env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PLAYBACK_", "LLM_", "JUDGE_"))}
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "PLAYBACK_ENV_FILE": os.path.join(ROOT, "does-not-exist.env"),
                "PYTHONPATH": ROOT})
    return env


class EntryPointsTest(unittest.TestCase):
    def test_every_declared_command_resolves_to_a_callable(self):
        with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as f:
            text = f.read()
        block = text.split("[project.scripts]", 1)[1].split("\n[", 1)[0]
        scripts = dict(re.findall(r'^([\w-]+)\s*=\s*"([^"]+)"', block, re.M))
        self.assertEqual(set(scripts), {"playback-eval", "playback-server"})
        for name, target in scripts.items():
            mod, _, fn = target.partition(":")
            self.assertTrue(callable(getattr(importlib.import_module(mod), fn)), name)

    def test_help_exits_zero_for_every_command(self):
        for mod in ("playback.cli", "playback.server"):
            p = subprocess.run([sys.executable, "-m", mod, "--help"], cwd=ROOT, env=_env(),
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, f"{mod}: {p.stderr}")
            self.assertIn("usage:", p.stdout)

    def test_server_options_reach_start_server(self):
        from playback.server import app as server_app
        seen = {}

        def fake_start(**kw):
            seen.update(kw)
            raise server_app.PortInUseError("stop here")

        real = server_app.start_server
        server_app.start_server = fake_start
        try:
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                server_app.main(["--port", "4555", "--host", "0.0.0.0", "--memory", "--key", "k", "--quiet"])
        finally:
            server_app.start_server = real
        self.assertEqual(seen, {"port": 4555, "host": "0.0.0.0", "data_dir": None, "api_key": "k", "quiet": True})


class EvalCommandTest(unittest.TestCase):
    def setUp(self):
        self.srv = start_server(port=0, data_dir=None, quiet=True, monitor_interval=0)
        self.tmp = tempfile.mkdtemp()
        self.cfg = os.path.join(self.tmp, "cmd_eval.py")
        with open(self.cfg, "w", encoding="utf-8") as f:
            f.write(CONFIG)

    def tearDown(self):
        self.srv.close()

    def _eval(self, *args):
        return subprocess.run([sys.executable, "-m", "playback.cli", "--server", self.srv.url, *args],
                              cwd=ROOT, env=_env(), capture_output=True, text=True, timeout=120)

    def test_json_mode_prints_only_json_on_stdout(self):
        self.assertEqual(self._eval("run", self.cfg, "--label", "good").returncode, 0)
        p = self._eval("run", self.cfg, "--label", "broken", "--baseline", "good", "--min", "correct=1", "--json")
        self.assertEqual(p.returncode, 1, p.stderr)               # gate fails, exit code unchanged by --json
        out = json.loads(p.stdout)                                # stdout is exactly one JSON document
        self.assertFalse(out["passed"])
        self.assertTrue(out["baselineId"].startswith("exp_"))
        self.assertIn("Running", p.stderr)                        # the human-readable output went to stderr
        self.assertIn("GATE FAILED", p.stderr)

    def test_scorer_that_applied_to_no_item_is_not_compared(self):
        self.assertEqual(self._eval("run", self.cfg, "--label", "v1").returncode, 0)
        p = self._eval("run", self.cfg, "--label", "v2", "--baseline", "v1", "--only", "a", "--fail-on-regression")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        comparison = p.stdout.split("Comparison", 1)[1]
        self.assertIn("correct", comparison)
        self.assertNotIn("only_for_b", comparison)                # n/a on one side: no fake drop to 0%


class CompareNotApplicableTest(unittest.TestCase):
    def test_scorer_with_no_applicable_items_is_left_out(self):
        def exp(eid, results):
            items = [{"itemId": f"i{n}", "itemHash": "h",
                      "trials": [{"scores": {} if r is None else {"s": {"pass": r}}}]} for n, r in enumerate(results)]
            return {"id": eid, "items": items, "summary": summarize_experiment(items, ["s"])}
        c = compare_experiments(exp("a", [True, True]), exp("b", [None, None]))
        self.assertNotIn("s", c["scorers"])
        self.assertEqual(c["pairedItems"], 2)


if __name__ == "__main__":
    unittest.main()
