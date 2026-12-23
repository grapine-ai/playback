"""Tool-level record/replay (0.2): pb.recorded_tool / run_tool / arun_tool, tool keys, the Replay tool queues, error
rebuilding, encode/decode, and ScoreContext.tool_calls(). No server needed: capture_run collects spans locally."""
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import asdict, dataclass

import playback as pb
from playback.evals import ScoreContext
from playback.fixtures import Replay, tool_key
from playback.tools import bind_arguments


class CustomerNotFound(Exception):
    """Module-level, so replay can rebuild it as the original class."""


def record(fn):
    """Run fn() as a traced run; return (value, spans, tool fixtures)."""
    r = pb.capture_run("rec", {}, lambda s: fn())
    return r, pb.tool_fixtures_from_spans(r.spans)


def replay(fn, tool_fixtures, http_fixtures=(), **opts):
    rp = Replay(list(http_fixtures), tool_fixtures=tool_fixtures, **opts)
    with pb.replaying(rp):
        r = pb.capture_run("rep", {}, lambda s: fn())
    return r, rp


def tfx(tool, arguments, result=None, **extra):
    return {"tool": tool, "arguments": arguments, "result": result, **extra}


class ToolKeyTest(unittest.TestCase):
    def test_argument_order_and_secrets_do_not_matter(self):
        self.assertEqual(tool_key("t", {"a": 1, "b": {"c": 2}, "api_key": "x"}),
                         tool_key("t", {"b": {"c": 2}, "a": 1, "api_key": "y"}))
        self.assertNotEqual(tool_key("t", {"a": 1}), tool_key("t", {"a": 2}))
        self.assertNotEqual(tool_key("t", {"a": 1}), tool_key("u", {"a": 1}))

    def test_ignore_args(self):
        self.assertEqual(tool_key("t", {"q": 1, "request_id": "r1"}, ["request_id"]),
                         tool_key("t", {"q": 1, "request_id": "r2"}, ["request_id"]))

    def test_bind_arguments(self):
        class Repo:
            def find(self, customer_id, limit=10, *, conn=None):
                pass
        args = bind_arguments(Repo.find, (Repo(), "C-1"), {"conn": object()})
        self.assertEqual(args, {"customer_id": "C-1", "limit": 10, "conn": "<object>"})  # self dropped, default applied


class ReplayToolQueueTest(unittest.TestCase):
    def test_recorded_order_then_repeat_last(self):
        r = Replay([], tool_fixtures=[tfx("t", {"q": 1}, 1), tfx("t", {"q": 1}, 2)])
        self.assertEqual([r.next_tool("t", {"q": 1})["result"] for _ in range(3)], [1, 2, 2])

    def test_exhausted_error_and_miss(self):
        r = Replay([], tool_fixtures=[tfx("t", {"q": 1}, 1)], on_exhausted="error")
        self.assertIsNotNone(r.next_tool("t", {"q": 1}))
        self.assertIsNone(r.next_tool("t", {"q": 1}))
        self.assertIsNone(r.next_tool("t", {"q": 2}))
        self.assertEqual(len(r.stats()["misses"]), 2)

    def test_serves_tool(self):
        r = Replay([], tool_fixtures=[tfx("t", {}, 1)])
        self.assertTrue(r.serves_tool("t"))
        self.assertFalse(r.serves_tool("other"))                       # never recorded: the function runs
        self.assertTrue(Replay([], strict_tools=True).serves_tool("other"))
        self.assertFalse(Replay([], tool_fixtures=[tfx("t", {}, 1)], tools="off").serves_tool("t"))
        with self.assertRaises(ValueError):
            Replay([], tools="maybe")

    def test_fixtures_inside_a_recorded_tool_are_not_unused(self):
        http = {"method": "GET", "url": "http://x/a", "request": {"body": ""}, "response": {"status": 200}, "parentTool": "t"}
        r = Replay([http], tool_fixtures=[tfx("t", {}, 1)])
        r.next_tool("t", {})
        self.assertEqual(r.stats()["unused"], 0)
        self.assertEqual(Replay([http], tool_fixtures=[tfx("t", {}, 1)], tools="off").stats()["unused"], 2)


class RecordedToolTest(unittest.TestCase):
    def setUp(self):
        fd, self.db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        with closing(sqlite3.connect(self.db)) as c, c:   # `with connect()` alone commits but does not close
            c.execute("CREATE TABLE customers (id TEXT PRIMARY KEY, name TEXT, tier TEXT)")
            c.execute("INSERT INTO customers VALUES ('C-1', 'Ada', 'gold'), ('C-2', 'Lin', 'silver')")
        self.calls = 0

    def tearDown(self):
        if os.path.exists(self.db):
            os.remove(self.db)

    def make_tool(self):
        @pb.recorded_tool("get_customer")
        def get_customer(customer_id: str) -> dict:
            self.calls += 1
            with closing(sqlite3.connect(self.db)) as c:
                c.row_factory = sqlite3.Row
                row = c.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
            if row is None:
                raise CustomerNotFound(customer_id)
            return dict(row)
        return get_customer

    def test_sqlite_tool_replays_without_the_database(self):
        get_customer = self.make_tool()

        def agent():
            a = get_customer("C-1")
            try:
                get_customer("C-9")
                missing = None
            except CustomerNotFound as e:
                missing = str(e)
            return a["tier"], get_customer("C-2")["name"], missing

        rec, tools = record(agent)
        self.assertIsNone(rec.error)
        self.assertEqual(rec.value, ("gold", "Lin", "C-9"))
        self.assertEqual([t["tool"] for t in tools], ["get_customer"] * 3)
        self.assertEqual(tools[1]["error"]["type"], "CustomerNotFound")

        os.remove(self.db)                                   # the database is gone: replay must not need it
        before = self.calls
        rep, rp = replay(agent, tools)
        self.assertIsNone(rep.error, rep.error)
        self.assertEqual(rep.value, rec.value)               # including the re-raised CustomerNotFound
        self.assertEqual(self.calls, before, "the tool function must not run in replay")
        self.assertEqual(rp.stats()["hits"], 3)
        self.assertTrue(all(s["attributes"].get("playback.replayed") for s in rep.spans if s["name"] == "tool get_customer"))

    def test_miss_raises_and_keeps_the_attempt_passthrough_runs(self):
        get_customer = self.make_tool()
        _, tools = record(lambda: get_customer("C-1"))
        rep, _ = replay(lambda: get_customer("C-2"), tools)
        self.assertIsInstance(rep.error, pb.ReplayMiss)
        span = next(s for s in rep.spans if "playback.tool_replay_miss" in s["attributes"])
        self.assertEqual(json.loads(span["attributes"]["playback.tool_replay_miss"])["arguments"], {"customer_id": "C-2"})
        rep, _ = replay(lambda: get_customer("C-2"), tools, on_miss="passthrough")
        self.assertEqual(rep.value["name"], "Lin")

    def test_unrecorded_tool_runs_unless_strict_and_off_runs(self):
        get_customer = self.make_tool()
        rep, _ = replay(lambda: get_customer("C-1"), [])
        self.assertEqual(rep.value["tier"], "gold")             # nothing recorded for this tool: it runs (0.1 recordings)
        rep, _ = replay(lambda: get_customer("C-1"), [], strict_tools=True)
        self.assertIsInstance(rep.error, pb.ReplayMiss)
        _, tools = record(lambda: get_customer("C-1"))
        before = self.calls
        rep, _ = replay(lambda: get_customer("C-1"), tools, tools="off")
        self.assertEqual(self.calls, before + 1)

    def test_unimportable_error_class_becomes_replayed_tool_error(self):
        class LocalError(Exception):
            pass

        def boom():
            raise LocalError("nope")
        _, tools = record(lambda: pb.run_tool("boom", {}, boom))
        rep, _ = replay(lambda: pb.run_tool("boom", {}, boom), tools)
        self.assertIsInstance(rep.error, pb.ReplayedToolError)
        self.assertIn("nope", str(rep.error))

    def test_non_json_result_is_not_recorded_encode_decode_fixes_it(self):
        @dataclass
        class Order:
            order_id: str
            total: float

        _, tools = record(lambda: pb.run_tool("get_order", {"id": "A"}, lambda: Order("A", 9.5)))
        self.assertEqual(tools, [])
        opts = {"encode": asdict, "decode": lambda d: Order(**d)}
        _, tools = record(lambda: pb.run_tool("get_order", {"id": "A"}, lambda: Order("A", 9.5), **opts))
        rep, _ = replay(lambda: pb.run_tool("get_order", {"id": "A"}, lambda: 1 / 0, **opts), tools)
        self.assertEqual(rep.value, Order("A", 9.5))

    def test_secret_arguments_are_redacted(self):
        r, tools = record(lambda: pb.run_tool("call", {"q": 1, "api_key": "sk-live"}, lambda: "ok"))
        self.assertEqual(tools[0]["arguments"]["api_key"], "[REDACTED]")
        self.assertNotIn("sk-live", json.dumps([s["attributes"] for s in r.spans]))

    def test_async_tools(self):
        calls = {"n": 0}

        @pb.recorded_tool
        async def search(q):
            calls["n"] += 1
            await asyncio.sleep(0)
            return [q, q.upper()]

        async def agent():
            return await search("tent"), await pb.arun_tool("echo", {"x": 1}, lambda: asyncio.sleep(0, result="e"))

        rec, tools = record(lambda: asyncio.run(agent()))
        self.assertEqual(rec.value, (["tent", "TENT"], "e"))
        before = calls["n"]
        rep, _ = replay(lambda: asyncio.run(agent()), tools)
        self.assertEqual((rep.value, calls["n"]), (rec.value, before))

    def test_run_tool_rejects_awaitables(self):
        async def f():
            return 1
        r, _ = record(lambda: pb.run_tool("t", {}, f))
        self.assertIsInstance(r.error, TypeError)

    def test_score_context_tool_calls(self):
        get_customer = self.make_tool()
        _, tools = record(lambda: get_customer("C-1"))
        rep, _ = replay(lambda: (get_customer("C-1"), get_customer("C-2")), tools)
        ctx = ScoreContext(input=None, expected=None, output=None, error=rep.error, latency_ms=0, spans=rep.spans)
        calls = ctx.tool_calls()
        self.assertEqual([(c["name"], c["arguments"], c["replayed"], c["missed"]) for c in calls],
                         [("get_customer", {"customer_id": "C-1"}, True, False),
                          ("get_customer", {"customer_id": "C-2"}, False, True)])
        self.assertEqual(calls[0]["result"]["tier"], "gold")


if __name__ == "__main__":
    unittest.main()
