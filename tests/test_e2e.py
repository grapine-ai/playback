"""End to end: SDK -> OTLP/JSON -> server -> REST API, record/replay through urllib, requests, httpx and httpx2, experiments,
datasets, suggestions, auth and gzip ingest. Everything in-process on ephemeral ports."""
import asyncio
import gzip
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import playback as pb
from playback.compare import compare_experiments
from playback.evals import ServerClient, contains_expected, no_errors, run_experiment
from playback.fixtures import fixtures_from_spans
from playback.otlp import decode_otlp, encode_spans
from playback.server import start_server

HITS = {"n": 0}


def _have(module: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(module) is not None


class Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _do(self):
        HITS["n"] += 1
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b""
        ctype = "application/json"
        if self.headers.get("x-amz-target"):   # an AWS JSON API call (botocore / boto3): answer like DynamoDB GetItem
            key = json.loads(raw)["Key"]["id"]["S"]
            data = json.dumps({"Item": {"id": {"S": key}, "n": {"N": str(HITS["n"])}}}).encode()
            ctype = "application/x-amz-json-1.0"
        else:
            body = json.loads(raw) if raw and raw.startswith(b"{") else {}
            data = json.dumps({"n": HITS["n"], "q": body.get("q"), "path": self.path, "traceparent": self.headers.get("traceparent")}).encode()
        self.send_response(503 if self.path.startswith("/boom") else 200)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _do


def get_json(url):
    with urllib.request.urlopen(url) as r:
        return json.loads(r.read())


class E2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = start_server(port=0, data_dir=None, quiet=True, monitor_interval=0)
        cls.up = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        cls.up_url = f"http://127.0.0.1:{cls.up.server_address[1]}"
        pb.init(cls.srv.url, service_name="test-agent", flush_interval=0.05)
        cls.client = ServerClient(cls.srv.url)

    @classmethod
    def tearDownClass(cls):
        pb.shutdown()
        cls.up.shutdown()
        cls.up.server_close()
        cls.srv.close()

    def api(self, path):
        return get_json(self.srv.url + path)

    def test_otlp_round_trip(self):
        span = {"traceId": "a" * 32, "spanId": "b" * 16, "parentSpanId": None, "name": "n", "kind": "client",
                "startMs": 1700000000123.5, "endMs": 1700000000223.25,
                "attributes": {"s": "x", "i": 7, "f": 1.5, "b": True, "arr": ["a", "b"]},
                "events": [{"name": "e", "timeMs": 1700000000150.0, "attributes": {"k": "v"}}], "status": {"code": "error", "message": "bad"}}
        [d] = decode_otlp(encode_spans([span], "svc"))
        self.assertEqual(d["attributes"], span["attributes"])
        self.assertEqual((d["kind"], d["status"]["code"], d["resource"]["service.name"]), ("client", "error", "svc"))
        self.assertAlmostEqual(d["startMs"], span["startMs"], places=2)

    def test_traced_run_reaches_server_with_tokens_cost_tool_and_fixture(self):
        with pb.span("agent.run", {"playback.input": "hello", "gen_ai.agent.name": "tester"}) as root:
            tid = root.trace_id
            with pb.llm(provider="anthropic", model="claude-haiku-5-5", messages=[{"role": "user", "content": "hi"}]) as call:
                call.record("yo", input_tokens=1000, output_tokens=500)
            with pb.tool("lookup", {"q": 1}) as t:
                t.result(get_json(f"{self.up_url}/ok?a=1"))
            root.set_attribute("playback.output", "done")
        pb.flush()
        tr = self.api(f"/api/traces/{tid}")
        s = tr["summary"]
        self.assertEqual((s["status"], s["agent"], s["inputTokens"], s["outputTokens"]), ("ok", "tester", 1000, 500))
        self.assertAlmostEqual(s["costUsd"], (1000 * 0.10 + 500 * 0.50) / 1e6)
        self.assertEqual((s["fixtures"], s["toolCalls"], s["output"]), (1, 1, "done"))
        http_span = next(x for x in tr["spans"] if x["attributes"].get("http.request.method") == "GET")
        tool_span = next(x for x in tr["spans"] if x["name"] == "tool lookup")
        self.assertEqual(http_span["parentSpanId"], tool_span["spanId"])
        [f] = self.api(f"/api/traces/{tid}/fixtures")["fixtures"]
        self.assertEqual(f["response"]["status"], 200)
        self.assertIn(tid, json.loads(f["response"]["body"])["traceparent"])  # traceparent was injected

    def _record_then_replay(self, do_call):
        """Record do_call() live, then replay it and prove the upstream was not contacted."""
        rec = pb.capture_run("rec", {}, lambda s: do_call())
        self.assertIsNone(rec.error)
        fixtures = fixtures_from_spans(rec.spans)
        before = HITS["n"]
        with pb.replaying(pb.Replay(fixtures)):
            rep = pb.capture_run("rep", {}, lambda s: do_call())
        self.assertIsNone(rep.error, rep.error)
        self.assertEqual(HITS["n"], before, "upstream must not be hit during replay")
        self.assertEqual(rep.value, rec.value)
        self.assertTrue(any(x["attributes"].get("playback.replayed") for x in rep.spans))
        return rec, rep

    def test_replay_urllib_get_post_and_error_status(self):
        def call():
            a = get_json(f"{self.up_url}/x?b=2&a=1")
            req = urllib.request.Request(f"{self.up_url}/p", data=json.dumps({"q": "hi", "api_key": "secret"}).encode(),
                                         headers={"content-type": "application/json"})
            with urllib.request.urlopen(req) as r:
                b = json.loads(r.read())
            try:
                urllib.request.urlopen(f"{self.up_url}/boom")
                c = None
            except urllib.error.HTTPError as e:
                c = (e.code, json.loads(e.read())["path"])
            return a["n"], b["q"], c
        rec, _ = self._record_then_replay(call)
        self.assertEqual(rec.value[2], (503, "/boom"))
        posted = next(f for f in fixtures_from_spans(rec.spans) if f["method"] == "POST")
        self.assertEqual(json.loads(posted["request"]["body"])["api_key"], "[REDACTED]")

    @unittest.skipUnless(_have("requests"), "requests not installed")
    def test_replay_requests(self):
        import requests

        def call():
            r = requests.post(f"{self.up_url}/r", json={"q": "req"})
            return r.status_code, r.json()["n"], requests.get(f"{self.up_url}/boom").status_code
        rec, _ = self._record_then_replay(call)
        self.assertEqual(rec.value[2], 503)

    @unittest.skipUnless(_have("httpx"), "httpx not installed")
    def test_replay_httpx_sync_and_async(self):
        import httpx

        def sync_call():
            with httpx.Client() as c:
                return c.get(f"{self.up_url}/h").json()["n"]
        self._record_then_replay(sync_call)

        async def async_call():
            async with httpx.AsyncClient() as c:
                return (await c.post(f"{self.up_url}/ah", json={"q": "a"})).json()["n"]
        self._record_then_replay(lambda: asyncio.run(async_call()))

    @unittest.skipUnless(_have("httpx2"), "httpx2 not installed")
    def test_replay_httpx2_sync_and_async(self):
        import httpx2   # the client recent openai SDKs use; same transport API as httpx

        def sync_call():
            with httpx2.Client() as c:
                return c.get(f"{self.up_url}/h2").json()["n"]
        rec, _ = self._record_then_replay(sync_call)
        self.assertEqual(len([x for x in rec.spans if x["attributes"].get("http.request.method")]), 1)  # recorded once

        async def async_call():
            async with httpx2.AsyncClient() as c:
                return (await c.post(f"{self.up_url}/ah2", json={"q": "a"})).json()["n"]
        self._record_then_replay(lambda: asyncio.run(async_call()))

    @unittest.skipUnless(_have("urllib3"), "urllib3 not installed")
    def test_replay_urllib3_direct(self):
        import urllib3
        pool = urllib3.PoolManager()

        def call():
            a = json.loads(pool.request("GET", f"{self.up_url}/u3?x=1").data)["n"]
            r = pool.request("POST", f"{self.up_url}/u3p", body=json.dumps({"q": "u3"}), headers={"content-type": "application/json"})
            streamed = pool.request("GET", f"{self.up_url}/u3s", preload_content=False)
            s = json.loads(b"".join(streamed.stream(8)))["path"]
            return a, json.loads(r.data)["q"], s, pool.request("GET", f"{self.up_url}/boom").status
        rec, _ = self._record_then_replay(call)
        self.assertEqual(rec.value[1:], ("u3", "/u3s", 503))

    @unittest.skipUnless(_have("requests") and _have("urllib3"), "requests/urllib3 not installed")
    def test_requests_on_urllib3_is_recorded_once(self):
        import requests
        r = pb.capture_run("once", {}, lambda s: requests.get(f"{self.up_url}/once").json()["n"])
        self.assertEqual(sum(1 for x in r.spans if "http.request.method" in x["attributes"]), 1)
        self.assertEqual(len(fixtures_from_spans(r.spans)), 1)

    @unittest.skipUnless(_have("botocore"), "botocore not installed")
    def test_replay_botocore_aws_sdk(self):
        import botocore.session
        client = botocore.session.get_session().create_client(
            "dynamodb", region_name="us-east-1", endpoint_url=self.up_url,
            aws_access_key_id="test", aws_secret_access_key="test")

        def call():
            item = client.get_item(TableName="orders", Key={"id": {"S": "TS-10007"}})["Item"]
            return item["id"]["S"], item["n"]["N"]
        rec, _ = self._record_then_replay(call)
        self.assertEqual(rec.value[0], "TS-10007")

    @unittest.skipUnless(_have("aiohttp"), "aiohttp not installed")
    def test_replay_aiohttp(self):
        import aiohttp

        async def call():
            async with aiohttp.ClientSession() as s:
                async with s.get(f"{self.up_url}/ai", params={"b": "2"}) as r:
                    a = (await r.json())["path"]
                r = await s.post(f"{self.up_url}/aip", json={"q": "aio"})
                b = (await r.json())["q"]
                chunks = b"".join([c async for c in (await s.get(f"{self.up_url}/aic")).content.iter_chunked(5)])
                try:
                    await s.get(f"{self.up_url}/boom", raise_for_status=True)
                    c = None
                except aiohttp.ClientResponseError as e:
                    c = e.status
                return a, b, json.loads(chunks)["path"], c, (await s.get(f"{self.up_url}/boom")).status
        rec, rep = self._record_then_replay(lambda: asyncio.run(call()))
        self.assertEqual(rec.value, ("/ai?b=2", "aio", "/aic", 503, 503))
        posted = next(f for f in fixtures_from_spans(rec.spans) if f["method"] == "POST")
        self.assertEqual(json.loads(posted["request"]["body"]), {"q": "aio"})

        async def open_ended():   # what ws_connect sends: must pass through untouched, not be buffered or recorded
            async with aiohttp.ClientSession() as s:
                r = await s.get(f"{self.up_url}/stream", read_until_eof=False, headers={"Upgrade": "websocket"})
                return type(r).__name__
        r = pb.capture_run("ws", {}, lambda s: asyncio.run(open_ended()))
        self.assertEqual((r.value, fixtures_from_spans(r.spans)), ("ClientResponse", []))

    def test_recorded_tool_shadows_http_inside_and_tools_off_replays_http(self):
        @pb.recorded_tool("lookup")
        def lookup(q):
            return get_json(f"{self.up_url}/lk?q={q}")["n"]
        rec = pb.capture_run("rec", {}, lambda s: lookup("a"))
        http_fx, tool_fx = fixtures_from_spans(rec.spans), pb.tool_fixtures_from_spans(rec.spans)
        self.assertEqual((len(http_fx), len(tool_fx), http_fx[0].get("parentTool")), (1, 1, "lookup"))
        before = HITS["n"]
        for mode in ("prefer", "off"):
            rp = pb.Replay(http_fx, tool_fixtures=tool_fx, tools=mode)
            with pb.replaying(rp):
                rep = pb.capture_run("rep", {}, lambda s: lookup("a"))
            self.assertEqual((rep.value, rp.stats()["unused"]), (rec.value, 0 if mode == "prefer" else 1))
        self.assertEqual(HITS["n"], before)

    def test_0_1_recording_replays_under_a_recorded_tool(self):
        def old_agent():
            with pb.tool("lookup", {"q": "b"}) as t:                 # 0.1 style: traced only, HTTP recorded
                return t.result(get_json(f"{self.up_url}/old?q=b")["n"])

        @pb.recorded_tool("lookup")
        def lookup(q):
            return get_json(f"{self.up_url}/old?q={q}")["n"]
        rec = pb.capture_run("rec", {}, lambda s: old_agent())
        before = HITS["n"]
        with pb.replaying(pb.Replay(fixtures_from_spans(rec.spans), tool_fixtures=pb.tool_fixtures_from_spans(rec.spans))):
            rep = pb.capture_run("rep", {}, lambda s: lookup("b"))
        self.assertEqual((rep.value, HITS["n"]), (rec.value, before))

    def test_experiment_replays_tool_results_through_the_server(self):
        db = {"TS-1": "shipped", "TS-2": "delivered"}
        calls = {"n": 0}

        @pb.recorded_tool("order_status")
        def order_status(order_id):
            calls["n"] += 1
            return db[order_id]                                      # stands in for a database / MCP lookup

        def agent(order_id, run):
            return f"{order_id} is {order_status(order_id)}"
        self.client.put_dataset("tool-ds", [{"id": k, "input": k, "expected": v} for k, v in db.items()])
        from playback.evals import record_dataset
        rec = record_dataset({"name": "tools", "dataset": "tool-ds", "agent": agent, "scorers": []}, client=self.client)
        pb.flush()
        f = self.api(f"/api/traces/{rec['items'][0]['traceId']}/fixtures")
        self.assertEqual((len(f["fixtures"]), len(f["toolFixtures"])), (0, 1))
        db.clear()                                                   # the "database" is gone
        before = calls["n"]
        r = run_experiment({"name": "tools", "dataset": "tool-ds", "agent": agent, "scorers": [contains_expected("correct")]},
                           client=self.client, label="replayed")
        self.assertEqual(r["summary"]["scorers"]["correct"]["rate"], 1.0)
        self.assertEqual(calls["n"], before)

    def test_replay_miss_raises_and_keeps_attempt(self):
        with pb.replaying(pb.Replay([])):
            r = pb.capture_run("miss", {}, lambda s: get_json(f"{self.up_url}/never"))
        self.assertIsInstance(r.error, pb.ReplayMiss)
        miss = next(x for x in r.spans if "playback.replay_miss" in x["attributes"])
        self.assertIn("/never", json.loads(miss["attributes"]["playback.replay_miss"])["url"])

    def test_live_hosts_are_traced_not_recorded(self):
        pb.set_skip_hosts(["127.0.0.1"])
        try:
            r = pb.capture_run("llm-host", {}, lambda s: get_json(f"{self.up_url}/llm"))
        finally:
            pb.set_skip_hosts(pb.DEFAULT_SKIP_HOSTS)
        http_span = next(x for x in r.spans if "http.request.method" in x["attributes"])
        self.assertEqual(http_span["attributes"]["playback.fixture.skipped"], "live_host")
        self.assertNotIn("playback.fixture", http_span["attributes"])

    def test_calls_outside_a_trace_are_untouched(self):
        before = HITS["n"]
        get_json(f"{self.up_url}/plain")
        self.assertEqual(HITS["n"], before + 1)

    def test_experiment_replay_and_regression_detection(self):
        def agent_for(variant):
            def agent(question, run):
                data = get_json(f"{self.up_url}/fact?q={question}")
                return f"{question}: {data['path']}" if variant == "good" else "I don't know"
            return agent
        items = [{"id": f"q{i}", "input": f"x{i}", "expected": f"x{i}"} for i in range(7)]
        self.client.put_dataset("e2e-ds", items)
        from playback.evals import record_dataset
        rec = record_dataset({"name": "e2e", "dataset": "e2e-ds", "agent": agent_for("good"), "scorers": []}, client=self.client)
        self.assertTrue(all(i.get("traceId") for i in rec["items"]))
        self.assertEqual(rec["version"], 1, "attaching fixtures must not create a new dataset version")
        before = HITS["n"]
        cfg = lambda v: {"name": "e2e", "dataset": "e2e-ds", "agent": agent_for(v), "scorers": [contains_expected("correct"), no_errors()]}  # noqa: E731
        a = run_experiment(cfg("good"), client=self.client, label="good")
        b = run_experiment(cfg("bad"), client=self.client, label="bad")
        self.assertEqual(HITS["n"], before, "experiments replay; the upstream is not called")
        self.assertEqual(a["summary"]["scorers"]["correct"]["rate"], 1.0)
        c = compare_experiments(a, b)
        self.assertEqual(c["scorers"]["correct"]["regressions"], 7)
        self.assertEqual(c["scorers"]["correct"]["verdict"], "regression")
        server_cmp = self.api(f"/api/compare?a={a['id']}&b={b['id']}")
        self.assertEqual(server_cmp["scorers"]["correct"]["p"], c["scorers"]["correct"]["p"])

    def test_async_agent_in_experiment(self):
        async def agent(question, run):
            await asyncio.sleep(0)
            return question.upper()
        r = run_experiment({"name": "async", "items": [{"id": "a", "input": "abc", "expected": "ABC"}], "agent": agent,
                            "scorers": [contains_expected()]}, client=self.client, live=True)
        self.assertEqual(r["summary"]["scorers"]["contains_expected"]["rate"], 1.0)

    def test_dataset_versioning(self):
        v1 = self.client.put_dataset("ver", [{"id": "a", "input": "1", "expected": "x"}])
        same = self.client.put_dataset("ver", [{"id": "a", "input": "1", "expected": "x", "traceId": "abc"}])
        v2 = self.client.upsert_items("ver", [{"id": "a", "expected": "y"}])
        self.assertEqual((v1["version"], same["version"], v2["version"]), (1, 1, 2))
        self.assertEqual(v2["items"][0]["input"], "1")
        self.assertEqual(self.client.dataset("ver")["versions"], [1, 2])

    def test_suggestion_approval_creates_regression_item(self):
        try:
            with pb.span("failing.run", {"playback.input": "please fail", "gen_ai.agent.name": "sugg"}):
                get_json(f"{self.up_url}/boom")
        except urllib.error.HTTPError:
            pass
        pb.flush()
        sugs = self.api("/api/suggestions")["suggestions"]
        s = next(x for x in sugs if x["type"] == "regression-test" and "please fail" in x["detail"])
        res = self.client.post(f"/api/suggestions/{s['id']}/approve")
        item = next(i for i in self.client.dataset("regressions")["items"] if i["id"] == res["itemId"])
        self.assertEqual((item["input"], item["traceId"]), ("please fail", s["traceId"]))

    def test_gzip_and_stock_otlp_ingest(self):
        body = {"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "vercel-app"}}]},
                "scopeSpans": [{"spans": [{"traceId": "c" * 32, "spanId": "d" * 16, "name": "ai.generateText", "kind": "SPAN_KIND_CLIENT",
                                           "startTimeUnixNano": "1700000000000000000", "endTimeUnixNano": "1700000001000000000",
                                           "attributes": [{"key": "ai.model.id", "value": {"stringValue": "claude-sonnet-5-5"}},
                                                          {"key": "ai.usage.promptTokens", "value": {"intValue": "100"}}],
                                           "status": {"code": "STATUS_CODE_OK"}}]}]}]}
        req = urllib.request.Request(self.srv.url + "/v1/traces", data=gzip.compress(json.dumps(body).encode()),
                                     headers={"content-type": "application/json", "content-encoding": "gzip"})
        urllib.request.urlopen(req).close()
        s = self.api(f"/api/traces/{'c' * 32}")["summary"]
        self.assertEqual((s["inputTokens"], s["models"], s["service"]), (100, ["claude-sonnet-5-5"], "vercel-app"))


class AuthTest(unittest.TestCase):
    def test_api_key_required_when_configured(self):
        srv = start_server(port=0, data_dir=None, api_key="sekret", quiet=True, monitor_interval=0)
        try:
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(srv.url + "/api/stats")
            self.assertEqual(cm.exception.code, 401)
            req = urllib.request.Request(srv.url + "/api/stats", headers={"x-playback-key": "sekret"})
            with urllib.request.urlopen(req) as r:
                self.assertEqual(r.status, 200)
            with urllib.request.urlopen(srv.url + "/") as r:  # the dashboard page itself is public; its data is not
                self.assertIn(b"playback", r.read())
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
