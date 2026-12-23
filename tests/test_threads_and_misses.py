"""Replay must reach calls made in the agent's own threads, and a caught ReplayMiss must still fail its case."""
from __future__ import annotations

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

import playback as pb
from playback.evals import custom, run_experiment


@pb.recorded_tool("lookup")
def lookup(key):
    LIVE.append(key)
    return "live"


LIVE: list[str] = []
FIXTURES = [{"tool": "lookup", "arguments": {"key": "a"}, "result": "recorded"}]


class Recording:
    """Stand in for the server: serve one recording and accept the finished experiment."""

    def __init__(self):
        self.saved = None

    def recording(self, trace_id):
        return [], FIXTURES

    def post(self, path, body):
        self.saved = body
        return {"id": "exp_1", "summary": {}}


class Base(unittest.TestCase):
    def setUp(self):
        pb.shutdown()
        pb.init("http://127.0.0.1:9", flush_interval=60)
        self.addCleanup(pb.shutdown)
        LIVE.clear()


class Threads(Base):
    def replayed(self, call):
        with pb.replaying(pb.Replay([], tool_fixtures=FIXTURES)), pb.span("run"):
            return call()

    def test_pool_worker_is_answered_from_the_recording(self):
        def call():
            with ThreadPoolExecutor(1) as pool:
                return pool.submit(lookup, "a").result()

        self.assertEqual(self.replayed(call), "recorded")
        self.assertEqual(LIVE, [])

    def test_plain_thread_is_answered_from_the_recording(self):
        def call():
            out = []
            t = threading.Thread(target=lambda: out.append(lookup("a")))
            t.start()
            t.join()
            return out[0]

        self.assertEqual(self.replayed(call), "recorded")
        self.assertEqual(LIVE, [])

    def test_reused_pool_worker_does_not_keep_an_earlier_run(self):
        with ThreadPoolExecutor(1) as pool:
            self.replayed(lambda: pool.submit(lookup, "a").result())
            self.assertIsNone(pool.submit(pb.active_span).result())
            self.assertEqual(pool.submit(lookup, "a").result(), "live")

    def test_shutdown_restores_the_standard_library(self):
        self.assertTrue(hasattr(threading.Thread.start, "__wrapped__"))
        pb.shutdown()
        self.assertFalse(hasattr(threading.Thread.start, "__wrapped__"))
        self.assertFalse(hasattr(ThreadPoolExecutor.submit, "__wrapped__"))


class CaughtMisses(Base):
    def run_agent(self, agent, **replay):
        client = Recording()
        result = run_experiment({"name": "t", "items": [{"id": "1", "input": "x", "traceId": "abc"}], "agent": agent,
                                 "scorers": [custom("ok", lambda c: True)], "replay": replay}, client=client)
        return result["items"][0]["trials"][0]["scores"], client.saved["scorers"]

    @staticmethod
    def swallowing(value, context):
        try:
            return lookup("not recorded")
        except Exception:
            return "handled"

    def test_a_caught_miss_fails_the_case(self):
        scores, scorers = self.run_agent(self.swallowing)
        self.assertFalse(scores["replay_miss"]["pass"])
        self.assertIn("TOOL lookup", scores["replay_miss"]["reason"])
        self.assertIn("replay_miss", scorers)

    def test_no_miss_adds_no_scorer(self):
        scores, scorers = self.run_agent(lambda value, context: lookup("a"))
        self.assertNotIn("replay_miss", scores)
        self.assertEqual(scorers, ["ok"])

    def test_the_rate_counts_every_replayed_case(self):
        client = Recording()
        items = [{"id": i, "input": i, "traceId": "abc"} for i in ("a", "a2", "missing")]
        run_experiment({"name": "t", "items": items, "scorers": [custom("ok", lambda c: True)],
                        "agent": lambda value, context: lookup(value[0] if value != "missing" else value)},
                       client=client)
        got = {i["itemId"]: i["trials"][0]["scores"]["replay_miss"]["pass"] for i in client.saved["items"]}
        self.assertEqual(got, {"a": True, "a2": True, "missing": False})

    def test_passthrough_is_not_a_miss(self):
        scores, _ = self.run_agent(self.swallowing, on_miss="passthrough")
        self.assertNotIn("replay_miss", scores)


if __name__ == "__main__":
    unittest.main()
