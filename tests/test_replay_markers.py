"""0.3 replay visibility: served calls say which recorded call answered them (playback.replay.source), repeats,
passthrough and ran-live are marked, trials name their recording, the CLI can replay one item or one trace, and
recording errors are kept on the dataset item."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import playback as pb
from playback.evals import ServerClient, record_dataset, run_experiment
from playback.fixtures import Replay, ReplayMiss, fixtures_from_spans
from playback.server import start_server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Up(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"path": self.path}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def attr(spans, key):
    return [s["attributes"].get(key) for s in spans if key in s["attributes"]]


class ReplayMarkersTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = start_server(port=0, data_dir=None, quiet=True, monitor_interval=0)
        cls.up = ThreadingHTTPServer(("127.0.0.1", 0), Up)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.up.server_address[1]}"
        pb.init(cls.srv.url, service_name="markers", flush_interval=0.05)
        cls.client = ServerClient(cls.srv.url)

    @classmethod
    def tearDownClass(cls):
        pb.shutdown()
        cls.up.shutdown()
        cls.up.server_close()
        cls.srv.close()

    def get(self, path):
        with urllib.request.urlopen(self.url + path) as r:
            return json.loads(r.read())

    def test_served_call_names_its_recorded_span_and_repeats_are_marked(self):
        rec = pb.capture_run("rec", {}, lambda s: self.get("/a"))
        fx = fixtures_from_spans(rec.spans)
        http_span = next(s for s in rec.spans if "playback.fixture" in s["attributes"])
        self.assertEqual(fx[0]["spanId"], http_span["spanId"])
        rp = Replay(fx)
        with pb.replaying(rp):
            rep = pb.capture_run("rep", {}, lambda s: (self.get("/a"), self.get("/a")))
        self.assertEqual(attr(rep.spans, "playback.replay.source"), [http_span["spanId"]] * 2)
        self.assertEqual(attr(rep.spans, "playback.replay.repeat"), [True])
        stored = json.loads(attr(rep.spans, "playback.fixture")[0])
        self.assertNotIn("spanId", stored)            # serve-only keys are not written into the replayed fixture
        self.assertNotIn("_repeat", stored)
        self.assertEqual(rp.stats()["hits"], 2)

    def test_passthrough_miss_is_marked_and_error_miss_is_not(self):
        rp = Replay([], on_miss="passthrough")
        with pb.replaying(rp):
            rep = pb.capture_run("rep", {}, lambda s: self.get("/new"))
        self.assertEqual(attr(rep.spans, "playback.replay.passthrough"), [True])
        with pb.replaying(Replay([])):
            rep = pb.capture_run("rep", {}, lambda s: self.get("/new"))
        self.assertIsInstance(rep.error, ReplayMiss)
        self.assertEqual(attr(rep.spans, "playback.replay.passthrough"), [])

    def test_recorded_tool_without_recordings_is_marked_ran_live(self):
        @pb.recorded_tool("lookup")
        def lookup(x):
            return {"x": x}

        with pb.replaying(Replay([])):
            rep = pb.capture_run("rep", {}, lambda s: lookup(1))
        self.assertEqual(attr(rep.spans, "playback.replay.ran_live"), [True])
        with pb.replaying(Replay([], tools="off")):
            rep = pb.capture_run("rep", {}, lambda s: lookup(1))
        self.assertEqual(attr(rep.spans, "playback.replay.ran_live"), [])   # tools="off" is a choice, not a warning
        rec = pb.capture_run("rec", {}, lambda s: lookup(2))
        tfx = pb.tool_fixtures_from_spans(rec.spans)
        with pb.replaying(Replay([], tool_fixtures=tfx)):
            rep = pb.capture_run("rep", {}, lambda s: lookup(2))
        self.assertEqual(attr(rep.spans, "playback.replay.source"), [tfx[0]["spanId"]])

    def test_trials_name_their_recording_and_only_filters_items(self):
        agent = lambda inp, ctx: self.get(f"/item/{inp}")  # noqa: E731
        scorer = pb.evals.scorers.custom("ok", lambda ctx: True)
        self.client.put_dataset("markers", [{"id": "a", "input": "1"}, {"id": "b", "input": "2"}])
        cfg = {"name": "markers", "dataset": "markers", "agent": agent, "scorers": [scorer],
               "replay": {"on_miss": "error"}}
        v = record_dataset(cfg, client=self.client)
        pb.flush()
        rec_ids = {i["id"]: i["traceId"] for i in v["items"]}
        seen = []
        res = run_experiment(cfg, client=self.client, label="m1", only=["b"], progress=seen.append)
        pb.flush()
        self.assertEqual([i["itemId"] for i in res["items"]], ["b"])
        trial = res["items"][0]["trials"][0]
        self.assertEqual(trial["recordingTraceId"], rec_ids["b"])
        self.assertEqual(seen, [{"done": 1, "total": 1, "itemId": "b"}])
        spans = self.client.get(f"/api/traces/{trial['traceId']}")["spans"]
        root = next(s for s in spans if not s.get("parentSpanId"))
        self.assertEqual(root["attributes"]["playback.recording"], rec_ids["b"])

    def test_record_errors_are_kept_on_the_item_without_a_new_version(self):
        def agent(inp, ctx):
            if inp == "boom":
                raise RuntimeError("backend down")
            return self.get("/ok")
        self.client.put_dataset("rec-err", [{"id": "ok", "input": "fine"}, {"id": "bad", "input": "boom"}])
        cfg = {"name": "rec-err", "dataset": "rec-err", "agent": agent, "scorers": []}
        v = record_dataset(cfg, client=self.client)
        self.assertEqual(v["version"], 1)
        items = {i["id"]: i for i in self.client.dataset("rec-err")["items"]}
        self.assertIn("backend down", items["bad"]["recordError"])
        self.assertNotIn("recordError", items["ok"])


class CliReplayTest(unittest.TestCase):
    """`playback-eval replay <trace>` and `run --only` through the CLI against the local server."""

    @classmethod
    def setUpClass(cls):
        cls.srv = start_server(port=0, data_dir=None, quiet=True, monitor_interval=0)
        cls.up = ThreadingHTTPServer(("127.0.0.1", 0), Up)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        cls.tmp = tempfile.mkdtemp()
        cls.cfg = os.path.join(cls.tmp, "cfg.py")
        with open(cls.cfg, "w", encoding="utf-8") as f:
            f.write(
                "import json, os, urllib.request\nfrom playback.evals.scorers import custom\n"
                "def agent(inp, ctx):\n"
                "    with urllib.request.urlopen(os.environ['UP'] + '/q/' + str(inp)) as r:\n"
                "        return json.loads(r.read())['path']\n"
                "def config(ctx):\n"
                "    return {'name': 'cli-demo', 'dataset': 'cli', 'agent': agent,\n"
                "            'scorers': [custom('ok', lambda c: c.error is None)], 'replay': {'on_miss': 'error'}}\n")
        cls.env = {**os.environ, "UP": f"http://127.0.0.1:{cls.up.server_address[1]}", "PYTHONDONTWRITEBYTECODE": "1",
                   "PLAYBACK_ENV_FILE": os.path.join(cls.tmp, "none.env"), "PYTHONPATH": ROOT}

    @classmethod
    def tearDownClass(cls):
        cls.up.shutdown()
        cls.up.server_close()
        cls.srv.close()

    def cli(self, *args):
        out = os.path.join(self.tmp, "result.json")
        p = subprocess.run([sys.executable, "-m", "playback.cli", "--server", self.srv.url, "--result-file", out, *args],
                           cwd=self.tmp, env=self.env, capture_output=True, text=True, timeout=120)
        with open(out, encoding="utf-8") as f:
            return p, json.load(f)

    def test_record_only_then_replay_one_trace(self):
        c = ServerClient(self.srv.url)
        c.put_dataset("cli", [{"id": "x", "input": "1"}, {"id": "y", "input": "2"}])
        p, res = self.cli("dataset", "record", "cli", self.cfg, "--only", "y")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(res["recorded"], 1)
        items = {i["id"]: i for i in c.dataset("cli")["items"]}
        self.assertNotIn("traceId", items["x"])
        p, res = self.cli("run", self.cfg, "--label", "v1", "--only", "y")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        exp = c.get(f"/api/experiments/{res['experimentId']}")
        self.assertEqual([i["itemId"] for i in exp["items"]], ["y"])
        p, res = self.cli("replay", items["y"]["traceId"], self.cfg, "--label", "again")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("replay: 1 served, 0 miss(es), 0 unused", p.stdout)
        self.assertNotIn("Open in playback", p.stdout)                # local mode returns no links
        exp = c.get(f"/api/experiments/{res['experimentId']}")
        self.assertEqual(exp["datasetName"], f"replay:{items['y']['traceId'][:8]}")
        self.assertEqual(exp["items"][0]["trials"][0]["recordingTraceId"], items["y"]["traceId"])

    def test_replay_of_a_trace_without_input_explains(self):
        p = subprocess.run([sys.executable, "-m", "playback.cli", "--server", self.srv.url, "replay", "f" * 32, self.cfg],
                           cwd=self.tmp, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 2)


if __name__ == "__main__":
    unittest.main()
