"""Spec 27 dashboard API tests: series, overview, pulse, sorted traces, compare verdict, dataset editing and auth."""
from __future__ import annotations

import importlib
import json
import time
import unittest
import urllib.error
import urllib.request
from urllib.parse import quote

from playback.compare import compare_experiments
from playback.otlp import encode_spans
from playback.server import start_server


def _http(url, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    request_headers = {"content-type": "application/json"}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, data=data, method=method, headers=request_headers)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read()
            payload = json.loads(raw) if raw else None
            return response.status, payload
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read()
            try:
                payload = json.loads(raw) if raw else None
            except ValueError:
                payload = raw.decode("utf-8", "replace")
            return exc.code, payload
        finally:
            exc.close()


def _token_attrs(input_tokens=0, output_tokens=0, cost_usd=None, **extra):
    attributes = {
        "gen_ai.usage.input_tokens": input_tokens,
        "gen_ai.usage.output_tokens": output_tokens,
        **extra,
    }
    if cost_usd is not None:
        attributes["playback.cost_usd"] = cost_usd
    return attributes


def _spans_for_trace(trace_id, start_ms, duration=100.0, span_count=1, status="ok",
                     attributes=None, name="agent.run"):
    end_ms = start_ms + duration
    root_status = "error" if status == "error" else "ok"
    spans = [{
        "traceId": trace_id,
        "spanId": "root",
        "parentSpanId": None,
        "name": name,
        "kind": "internal",
        "startMs": float(start_ms),
        "endMs": float(end_ms),
        "attributes": dict(attributes or {}),
        "events": [],
        "status": {"code": root_status, "message": ""},
    }]
    for index in range(1, span_count):
        child_status = "error" if status == "degraded" and index == 1 else "ok"
        spans.append({
            "traceId": trace_id,
            "spanId": f"child-{index}",
            "parentSpanId": "root",
            "name": "child",
            "kind": "internal",
            "startMs": float(start_ms),
            "endMs": float(end_ms),
            "attributes": {},
            "events": [],
            "status": {"code": child_status, "message": ""},
        })
    return spans


def _comparison_item(item_id, item_hash, passed=True, scorer="correct"):
    return {
        "itemId": item_id,
        "itemHash": item_hash,
        "input": f"input-{item_id}",
        "expected": None,
        "trials": [{
            "output": f"output-{item_id}",
            "error": None,
            "traceId": None,
            "latencyMs": 10,
            "inputTokens": 5,
            "outputTokens": 5,
            "costUsd": 0.0,
            "scores": {scorer: {"pass": bool(passed), "score": 1.0 if passed else 0.0, "reason": ""}},
        }],
    }


class _ServerCase(unittest.TestCase):
    API_KEY = None

    @classmethod
    def setUpClass(cls):
        cls.srv = start_server(port=0, data_dir=None, api_key=cls.API_KEY, quiet=True, monitor_interval=0)

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    def setUp(self):
        self.srv = type(self).srv
        self.srv.app.summaries.clear()
        self.srv.store.db.clear()
        self.srv.store.db.update({
            "spans": {},
            "datasets": {},
            "experiments": [],
            "alerts": [],
            "suggestionState": {},
        })

    def call(self, method, path, body=None, headers=None):
        return _http(self.srv.url + path, method, body, headers)

    def seed_spans(self, spans):
        status, payload = self.call("POST", "/v1/traces", encode_spans(spans, "test-svc"))
        self.assertEqual(status, 200, payload)
        return payload

    def create_experiment_with_items(self, name, items, *, dataset_name=None, scorer="correct"):
        body = {"name": name, "datasetName": dataset_name, "scorers": [scorer], "items": items}
        status, payload = self.call("POST", "/api/experiments", body)
        self.assertEqual(status, 200, payload)
        return payload

    def create_experiment(self, name, results, *, dataset_name=None, scorer="correct"):
        items = [_comparison_item(f"i{index:02d}", f"h{index:02d}", passed, scorer)
                 for index, passed in enumerate(results)]
        return self.create_experiment_with_items(name, items, dataset_name=dataset_name, scorer=scorer)

    def create_hero_pair(self, name="hero", dataset_name="hero-ds"):
        baseline = self.create_experiment(name, [True] * 24, dataset_name=dataset_name)
        candidate = self.create_experiment(name, [False] * 8 + [True] * 16, dataset_name=dataset_name)
        return baseline["id"], candidate["id"]


class SeriesBuckets(unittest.TestCase):
    def series_module(self):
        try:
            module = importlib.import_module("playback.server.series")
        except ImportError as exc:
            self.fail(f"playback.server.series is missing: {exc}")
        for name in ("RANGES", "bucket_series"):
            if not hasattr(module, name):
                self.fail(f"playback.server.series.{name} is missing")
        return module

    def test_ranges_constant_and_fixed_bucket_counts(self):
        module = self.series_module()
        self.assertEqual(module.RANGES, {
            "24h": (86_400_000, 3_600_000),
            "7d": (604_800_000, 21_600_000),
            "30d": (2_592_000_000, 86_400_000),
        })
        now = 1_700_000_000_000
        for range_name, expected_count in (("24h", 24), ("7d", 28), ("30d", 30)):
            window, bucket = module.RANGES[range_name]
            with self.subTest(range_name=range_name):
                series = module.bucket_series([], range_name, now)
                self.assertEqual(set(series), {"fromMs", "toMs", "bucketMs", "points"})
                self.assertEqual(series["fromMs"], now - window)
                self.assertEqual(series["toMs"], now)
                self.assertEqual(series["bucketMs"], bucket)
                self.assertEqual(len(series["points"]), expected_count)
                for index, point in enumerate(series["points"]):
                    self.assertEqual(set(point), {"t", "traces", "errorRate", "costUsd"})
                    self.assertEqual(point["t"], series["fromMs"] + index * bucket)
                    self.assertEqual(point["traces"], 0)
                    self.assertEqual(point["errorRate"], 0)
                    self.assertEqual(point["costUsd"], 0)

    def test_fixed_range_filters_non_production_and_applies_boundaries(self):
        module = self.series_module()
        now = 1_700_000_000_000
        window, bucket = module.RANGES["24h"]
        start = now - window
        summaries = [
            {"startMs": start + 5 * bucket + 100, "status": "ok", "costUsd": 0.25},
            {"startMs": start + 5 * bucket + 200, "status": "error", "costUsd": 0.75},
            {"startMs": start + 5 * bucket + 300, "status": "error", "costUsd": 99.0, "experiment": "e/1"},
            {"startMs": start + 5 * bucket + 400, "status": "error", "costUsd": 99.0, "replayed": True},
            {"startMs": start, "status": "ok"},
            {"startMs": now, "status": "ok", "costUsd": 0.1},
            {"startMs": start - 1, "status": "ok", "costUsd": 10.0},
            {"startMs": now + 1, "status": "error", "costUsd": 10.0},
        ]
        series = module.bucket_series(summaries, "24h", now)
        self.assertEqual((series["fromMs"], series["toMs"], series["bucketMs"]), (start, now, bucket))
        points = series["points"]
        self.assertEqual(len(points), 24)
        self.assertEqual(points[5]["traces"], 2)
        self.assertEqual(points[5]["errorRate"], 0.5)
        self.assertAlmostEqual(points[5]["costUsd"], 1.0)
        self.assertEqual(points[0]["traces"], 1)
        self.assertEqual(points[0]["errorRate"], 0)
        self.assertEqual(points[23]["traces"], 1)
        self.assertAlmostEqual(points[23]["costUsd"], 0.1)
        self.assertEqual(sum(point["traces"] for point in points), 4)
        for point in points:
            if point["traces"] == 0:
                self.assertEqual(point["errorRate"], 0)

    def test_all_range_long_and_short_spans(self):
        module = self.series_module()
        now = 1_700_000_000_000
        first = now - 10_000_000
        later = now - 1_500_000
        summaries = [
            {"startMs": first, "status": "error", "costUsd": 0.5},
            {"startMs": later, "status": "ok", "costUsd": 0.25},
            {"startMs": now - 500_000, "status": "error", "costUsd": 99.0, "replayed": True},
            {"startMs": first - 1000, "status": "ok", "costUsd": 99.0, "experiment": "e/1"},
        ]
        series = module.bucket_series(summaries, "all", now)
        self.assertEqual((series["fromMs"], series["toMs"]), (first, now))
        expected_bucket = max(60_000, (now - first) / 30)
        self.assertAlmostEqual(series["bucketMs"], expected_bucket, places=6)
        self.assertGreaterEqual(series["bucketMs"], 60_000)
        self.assertEqual(len(series["points"]), 30)
        for index, point in enumerate(series["points"]):
            self.assertAlmostEqual(point["t"], series["fromMs"] + index * series["bucketMs"], places=6)
        self.assertEqual(sum(point["traces"] for point in series["points"]), 2)
        self.assertEqual(series["points"][0]["traces"], 1)
        self.assertEqual(series["points"][0]["errorRate"], 1.0)
        self.assertAlmostEqual(series["points"][0]["costUsd"], 0.5)
        later_index = int((later - first) // expected_bucket)
        self.assertEqual(series["points"][later_index]["traces"], 1)
        self.assertEqual(series["points"][later_index]["errorRate"], 0)
        self.assertAlmostEqual(series["points"][later_index]["costUsd"], 0.25)

        short_first = now - 600_000
        short = module.bucket_series([
            {"startMs": short_first, "status": "ok"},
            {"startMs": now, "status": "ok"},
        ], "all", now)
        self.assertEqual((short["fromMs"], short["toMs"], short["bucketMs"]), (short_first, now, 60_000))
        self.assertEqual(len(short["points"]), 30)
        self.assertEqual(short["points"][0]["traces"], 1)
        self.assertEqual(short["points"][10]["traces"], 1)

    def test_all_range_empty_and_future_first_trace(self):
        module = self.series_module()
        now = 1_700_000_000_000
        empty = module.bucket_series([], "all", now)
        self.assertEqual(empty["fromMs"], now - 1_800_000)
        self.assertEqual(empty["toMs"], now)
        self.assertEqual(empty["bucketMs"], 60_000)
        self.assertEqual(len(empty["points"]), 30)
        self.assertTrue(all(point["traces"] == 0 and point["errorRate"] == 0 and point["costUsd"] == 0
                            for point in empty["points"]))
        future = module.bucket_series([{"startMs": now + 5_000, "status": "ok"}], "all", now)
        self.assertEqual((future["fromMs"], future["toMs"], future["bucketMs"]), (now, now, 60_000))
        self.assertEqual(len(future["points"]), 30)
        self.assertEqual(sum(point["traces"] for point in future["points"]), 0)
        non_prod = module.bucket_series([
            {"startMs": now - 1000, "status": "error", "experiment": "e/1"},
            {"startMs": now - 1000, "status": "error", "replayed": True},
        ], "all", now)
        self.assertEqual((non_prod["fromMs"], non_prod["toMs"], non_prod["bucketMs"]), (now - 1_800_000, now, 60_000))
        self.assertEqual(sum(point["traces"] for point in non_prod["points"]), 0)

    def test_unknown_range_raises_value_error(self):
        module = self.series_module()
        for range_name in ("bogus", "", "24H"):
            with self.subTest(range_name=range_name):
                with self.assertRaises(ValueError):
                    module.bucket_series([], range_name, 1_700_000_000_000)


class Overview(_ServerCase):
    def test_empty_overview_shape_stats_keys_and_defaults(self):
        status, stats = self.call("GET", "/api/stats")
        self.assertEqual(status, 200)
        status, overview = self.call("GET", "/api/overview")
        self.assertEqual(status, 200, overview)
        self.assertEqual(set(overview), {"stats", "range", "series", "latestComparison", "openAlerts", "latestMs"})
        self.assertEqual(overview["range"], "24h")
        self.assertEqual(set(overview["stats"]), set(stats))
        self.assertEqual(overview["stats"]["traces"], 0)
        self.assertEqual(overview["stats"]["alerts"], 0)
        self.assertEqual(overview["stats"]["experiments"], 0)
        self.assertEqual(set(overview["series"]), {"fromMs", "toMs", "bucketMs", "points"})
        self.assertEqual(len(overview["series"]["points"]), 24)
        self.assertEqual(overview["series"]["bucketMs"], 3_600_000)
        self.assertEqual(overview["series"]["toMs"] - overview["series"]["fromMs"], 86_400_000)
        self.assertIsNone(overview["latestComparison"])
        self.assertEqual(overview["openAlerts"], {"count": 0, "latest": []})
        self.assertEqual(overview["latestMs"], 0)

    def test_range_selector_point_counts_and_buckets(self):
        cases = (
            ("24h", 24, 86_400_000, 3_600_000),
            ("7d", 28, 604_800_000, 21_600_000),
            ("30d", 30, 2_592_000_000, 86_400_000),
        )
        for range_name, count, window, bucket in cases:
            with self.subTest(range_name=range_name):
                status, overview = self.call("GET", f"/api/overview?range={range_name}")
                self.assertEqual(status, 200, overview)
                self.assertEqual(overview["range"], range_name)
                self.assertEqual(len(overview["series"]["points"]), count)
                self.assertEqual(overview["series"]["bucketMs"], bucket)
                self.assertEqual(overview["series"]["toMs"] - overview["series"]["fromMs"], window)
        status, all_range = self.call("GET", "/api/overview?range=all")
        self.assertEqual(status, 200, all_range)
        self.assertEqual(all_range["range"], "all")
        self.assertEqual(len(all_range["series"]["points"]), 30)
        self.assertEqual(all_range["series"]["bucketMs"], 60_000)
        self.assertEqual(all_range["series"]["toMs"] - all_range["series"]["fromMs"], 1_800_000)

    def test_invalid_range_returns_400(self):
        status, payload = self.call("GET", "/api/overview?range=1y")
        self.assertEqual(status, 400, payload)
        error = str(payload.get("error", "")).lower()
        self.assertIn("range", error)
        self.assertIn("24h", error)
        self.assertIn("all", error)

    def test_stats_and_series_reflect_production_traces_only(self):
        base = int(time.time() * 1000)
        self.seed_spans(
            _spans_for_trace("a" * 32, base - 2000, attributes=_token_attrs(
                10, 5, 0.01, **{"gen_ai.agent.name": "alpha", "playback.input": "hello", "playback.output": "done"}))
            + _spans_for_trace("b" * 32, base - 1000, status="error", attributes=_token_attrs(
                10, 5, 0.02, **{"gen_ai.agent.name": "alpha", "playback.input": "bad", "playback.output": "nope"}))
            + _spans_for_trace("c" * 32, base - 500, attributes={
                "playback.experiment": "e/1", **_token_attrs(1, 1, 9.0)})
            + _spans_for_trace("d" * 32, base - 400, attributes={
                "playback.replayed": True, **_token_attrs(1, 1, 9.0)})
        )
        status, stats = self.call("GET", "/api/stats")
        self.assertEqual(status, 200, stats)
        status, overview = self.call("GET", "/api/overview?range=24h")
        self.assertEqual(status, 200, overview)
        self.assertEqual(overview["stats"], stats)
        self.assertEqual(overview["stats"]["traces"], 2)
        self.assertEqual(overview["stats"]["errorRate"], 0.5)
        self.assertEqual(overview["stats"]["degradedRate"], 0)
        self.assertAlmostEqual(overview["stats"]["costUsd"], 0.03)
        self.assertEqual(overview["stats"]["tokens"], 30)
        self.assertAlmostEqual(overview["latestMs"], base - 1000, places=3)
        self.assertIsNone(overview["latestComparison"])
        points = overview["series"]["points"]
        self.assertEqual(sum(point["traces"] for point in points), 2)
        self.assertAlmostEqual(sum(point["costUsd"] for point in points), 0.03)

    def test_open_alerts_count_and_latest_three_newest_first(self):
        alerts = [
            {"id": "al_1", "ts": 1000, "key": "error-rate:alpha", "fingerprint": "f1", "type": "error-rate",
             "severity": "critical", "group": "alpha", "message": "m1", "value": 0.2, "traces": []},
            {"id": "al_2", "ts": 2000, "key": "error-rate:alpha", "fingerprint": "f2", "type": "error-rate",
             "severity": "critical", "group": "alpha", "message": "m2", "value": 0.3, "traces": []},
            {"id": "al_3", "ts": 3000, "key": "tool-errors:alpha", "fingerprint": "f3", "type": "tool-errors",
             "severity": "warning", "group": "alpha", "message": "m3", "value": 0.4, "traces": []},
            {"id": "al_4", "ts": 4000, "key": "outliers:alpha", "fingerprint": "f4", "type": "outliers",
             "severity": "info", "group": "alpha", "message": "m4", "value": 2.0, "traces": []},
        ]
        self.srv.store.db["alerts"].extend(alerts)
        status, overview = self.call("GET", "/api/overview")
        self.assertEqual(status, 200, overview)
        self.assertEqual(overview["openAlerts"]["count"], 4)
        self.assertEqual([alert["id"] for alert in overview["openAlerts"]["latest"]], ["al_4", "al_3", "al_2"])
        self.assertEqual(overview["openAlerts"]["latest"], list(reversed(alerts))[:3])
        self.assertEqual(overview["stats"]["alerts"], 4)

    def test_latest_comparison_null_with_fewer_than_two_experiments(self):
        created = self.create_experiment("solo", [True] * 4, dataset_name="solo-ds")
        self.assertTrue(created["id"])
        status, overview = self.call("GET", "/api/overview")
        self.assertEqual(status, 200, overview)
        self.assertIsNone(overview["latestComparison"])

    def test_latest_comparison_hero_pair_has_regression_headline(self):
        baseline_id, candidate_id = self.create_hero_pair()
        status, overview = self.call("GET", "/api/overview")
        self.assertEqual(status, 200, overview)
        latest = overview["latestComparison"]
        self.assertIsNotNone(latest)
        self.assertEqual(latest["baseline"], baseline_id)
        self.assertEqual(latest["candidate"], candidate_id)
        self.assertEqual(latest["verdict"]["state"], "regression")
        self.assertEqual(latest["verdict"]["headline"], "Don't ship: 8 of 24 cases got worse (p = 0.0078)")

    def test_latest_comparison_gate_baseline_wins_over_name_fallback(self):
        first = self.create_experiment("demo", [True] * 24, dataset_name="ds")
        newer = self.create_experiment("demo", [False] * 8 + [True] * 16, dataset_name="ds")
        candidate = self.create_experiment("demo", [False] * 8 + [True] * 16, dataset_name="ds")
        status, gate = self.call("POST", f"/api/experiments/{candidate['id']}/gate",
                                 {"baseline": first["id"], "passed": False})
        self.assertEqual(status, 200, gate)
        status, overview = self.call("GET", "/api/overview")
        self.assertEqual(status, 200, overview)
        latest = overview["latestComparison"]
        self.assertIsNotNone(latest)
        self.assertEqual(latest["baseline"], first["id"])
        self.assertEqual(latest["candidate"], candidate["id"])
        self.assertEqual(latest["verdict"]["state"], "regression")
        self.assertNotEqual(latest["baseline"], newer["id"])

    def test_latest_comparison_missing_gate_baseline_falls_back_to_name_dataset(self):
        first = self.create_experiment("demo", [True] * 24, dataset_name="ds")
        newer = self.create_experiment("demo", [True] * 24, dataset_name="ds")
        candidate = self.create_experiment("demo", [False] * 8 + [True] * 16, dataset_name="ds")
        status, gate = self.call("POST", f"/api/experiments/{candidate['id']}/gate",
                                 {"baseline": "not-an-existing-experiment", "passed": False})
        self.assertEqual(status, 200, gate)
        status, overview = self.call("GET", "/api/overview")
        self.assertEqual(status, 200, overview)
        latest = overview["latestComparison"]
        self.assertIsNotNone(latest)
        self.assertEqual(latest["baseline"], newer["id"])
        self.assertEqual(latest["candidate"], candidate["id"])
        self.assertEqual(latest["verdict"]["state"], "regression")
        self.assertNotEqual(latest["baseline"], first["id"])

    def test_latest_comparison_name_dataset_fallback_requires_both_fields(self):
        matching = self.create_experiment("demo", [True] * 24, dataset_name="ds1")
        self.create_experiment("demo", [True] * 24, dataset_name="ds2")
        candidate = self.create_experiment("demo", [False] * 8 + [True] * 16, dataset_name="ds1")
        status, overview = self.call("GET", "/api/overview")
        self.assertEqual(status, 200, overview)
        latest = overview["latestComparison"]
        self.assertIsNotNone(latest)
        self.assertEqual(latest["baseline"], matching["id"])
        self.assertEqual(latest["candidate"], candidate["id"])

    def test_latest_comparison_null_when_no_matching_name_and_dataset(self):
        self.create_experiment("alpha", [True] * 4, dataset_name="ds1")
        self.create_experiment("beta", [True] * 4, dataset_name="ds2")
        status, overview = self.call("GET", "/api/overview")
        self.assertEqual(status, 200, overview)
        self.assertIsNone(overview["latestComparison"])
        self.create_experiment("alpha", [True] * 4, dataset_name="ds2")
        status, overview = self.call("GET", "/api/overview")
        self.assertEqual(status, 200, overview)
        self.assertIsNone(overview["latestComparison"])


class Pulse(_ServerCase):
    def _seed(self):
        base = 1_700_000_000_000
        self.seed_spans(
            _spans_for_trace("a" * 32, base, attributes={"gen_ai.agent.name": "alpha"})
            + _spans_for_trace("b" * 32, base + 1000, attributes={"gen_ai.agent.name": "alpha"})
            + _spans_for_trace("c" * 32, base + 2000, attributes={"playback.experiment": "e/1"})
            + _spans_for_trace("d" * 32, base + 3000, attributes={"playback.replayed": True})
        )
        self.srv.store.db["alerts"].extend([
            {"id": "al_1", "ts": base + 1000, "key": "k1", "fingerprint": "f1", "type": "error-rate",
             "severity": "critical", "group": "alpha", "message": "m1", "value": 0.2, "traces": []},
            {"id": "al_2", "ts": base + 2000, "key": "k2", "fingerprint": "f2", "type": "error-rate",
             "severity": "critical", "group": "alpha", "message": "m2", "value": 0.3, "traces": []},
        ])
        return base

    def test_pulse_strict_since_boundary_and_latest_ms(self):
        base = self._seed()
        expected_latest = base + 1000
        cases = (
            (base, 1, 2),
            (base + 1000, 0, 1),
            (base + 2000, 0, 0),
            (base - 1, 2, 2),
            (base + 500, 1, 2),
        )
        for since, new_traces, new_alerts in cases:
            with self.subTest(since=since):
                status, payload = self.call("GET", f"/api/pulse?since={since}")
                self.assertEqual(status, 200, payload)
                self.assertEqual(set(payload), {"newTraces", "newAlerts", "latestMs"})
                self.assertEqual(payload["newTraces"], new_traces)
                self.assertEqual(payload["newAlerts"], new_alerts)
                self.assertAlmostEqual(payload["latestMs"], expected_latest, places=3)

    def test_pulse_missing_since_defaults_to_zero_and_zero_is_valid(self):
        base = self._seed()
        for query in ("", "?since=0"):
            with self.subTest(query=query):
                status, payload = self.call("GET", "/api/pulse" + query)
                self.assertEqual(status, 200, payload)
                self.assertEqual(payload["newTraces"], 2)
                self.assertEqual(payload["newAlerts"], 2)
                self.assertAlmostEqual(payload["latestMs"], base + 1000, places=3)

    def test_pulse_invalid_since_returns_400(self):
        self._seed()
        for raw in ("abc", "-1", "NaN", "inf", "Infinity"):
            with self.subTest(raw=raw):
                status, payload = self.call("GET", f"/api/pulse?since={raw}")
                self.assertEqual(status, 400, payload)
                error = str(payload.get("error", "")).lower()
                self.assertIn("since", error)

    def test_pulse_empty_server_returns_zero(self):
        status, payload = self.call("GET", "/api/pulse?since=0")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload, {"newTraces": 0, "newAlerts": 0, "latestMs": 0})


class TracesQuery(_ServerCase):
    IDS = {"a": "a" * 32, "b": "b" * 32, "c": "c" * 32}

    def _seed_sortable(self):
        base = 1_700_000_000_000
        self.seed_spans(
            _spans_for_trace(self.IDS["a"], base + 1000, duration=300, status="ok", attributes=_token_attrs(
                40, 60, 0.03, **{"gen_ai.agent.name": "alpha", "playback.input": "hello", "playback.output": "fine"}))
            + _spans_for_trace(self.IDS["b"], base + 2000, duration=100, span_count=3, status="error",
                               attributes=_token_attrs(
                                   300, 200, 0.01,
                                   **{"gen_ai.agent.name": "beta", "playback.input": "needle here",
                                      "playback.output": "boom"}))
            + _spans_for_trace(self.IDS["c"], base + 3000, duration=200, span_count=2, status="degraded",
                               attributes=_token_attrs(
                                   200, 0, 0.02,
                                   **{"gen_ai.agent.name": "alpha", "playback.input": "something",
                                      "playback.output": "hmm"}))
        )
        return base

    def _ids(self, query):
        status, payload = self.call("GET", "/api/traces?" + query)
        self.assertEqual(status, 200, payload)
        self.assertEqual(set(payload), {"total", "traces"})
        return payload["total"], [trace["traceId"] for trace in payload["traces"]]

    def test_sort_defaults_and_each_key_in_both_orders(self):
        self._seed_sortable()
        a, b, c = self.IDS["a"], self.IDS["b"], self.IDS["c"]
        cases = (
            ("limit=100", [c, b, a]),
            ("sort=when&order=asc&limit=100", [a, b, c]),
            ("sort=when&order=desc&limit=100", [c, b, a]),
            ("sort=duration&order=asc&limit=100", [b, c, a]),
            ("sort=duration&order=desc&limit=100", [a, c, b]),
            ("sort=tokens&order=asc&limit=100", [a, c, b]),
            ("sort=tokens&order=desc&limit=100", [b, c, a]),
            ("sort=cost&order=asc&limit=100", [b, c, a]),
            ("sort=cost&order=desc&limit=100", [a, c, b]),
            ("sort=spans&order=asc&limit=100", [a, c, b]),
            ("sort=spans&order=desc&limit=100", [b, c, a]),
            ("sort=status&order=asc&limit=100", [c, b, a]),
            ("sort=status&order=desc&limit=100", [a, b, c]),
            ("sort=duration&limit=100", [a, c, b]),
            ("order=asc&limit=100", [a, b, c]),
            ("sort=status&limit=100", [a, b, c]),
        )
        for query, expected in cases:
            with self.subTest(query=query):
                total, ids = self._ids(query)
                self.assertEqual(total, 3)
                self.assertEqual(ids, expected)

    def test_ties_are_broken_by_trace_id_ascending(self):
        base = 1_700_000_000_000
        low_id, high_id = "1" * 32, "2" * 32
        attrs = _token_attrs(1, 1, 0.0)
        self.seed_spans(
            _spans_for_trace(high_id, base, duration=100, attributes=attrs)
            + _spans_for_trace(low_id, base, duration=100, attributes=attrs)
        )
        for query in ("", "sort=when&order=asc", "sort=duration&order=desc", "sort=tokens&order=asc"):
            with self.subTest(query=query):
                total, ids = self._ids(query or "limit=100")
                self.assertEqual(total, 2)
                self.assertEqual(ids, [low_id, high_id])

    def test_sort_happens_before_paging(self):
        self._seed_sortable()
        a, b, c = self.IDS["a"], self.IDS["b"], self.IDS["c"]
        total, ids = self._ids("sort=duration&order=asc&limit=2&offset=1")
        self.assertEqual(total, 3)
        self.assertEqual(ids, [c, a])
        total, ids = self._ids("sort=duration&order=asc&limit=1&offset=0")
        self.assertEqual(total, 3)
        self.assertEqual(ids, [b])
        total, ids = self._ids("limit=1&offset=1")
        self.assertEqual(total, 3)
        self.assertEqual(ids, [b])

    def test_time_bounds_are_inclusive_and_from_after_to_is_empty(self):
        base = self._seed_sortable()
        a, b, c = self.IDS["a"], self.IDS["b"], self.IDS["c"]
        cases = (
            (f"from={base + 2000}", 2, [c, b]),
            (f"to={base + 2000}", 2, [b, a]),
            (f"from={base + 2000}&to={base + 2000}", 1, [b]),
            (f"from={base + 2999}&to={base + 3000}&sort=when&order=asc", 1, [c]),
            (f"from={base + 3000}&to={base + 1000}", 0, []),
            (f"from={base + 3001}", 0, []),
            (f"to={base + 999}", 0, []),
            (f"from={base + 2000}&limit=1", 2, [c]),
        )
        for query, expected_total, expected_ids in cases:
            with self.subTest(query=query):
                total, ids = self._ids(query)
                self.assertEqual(total, expected_total)
                self.assertEqual(ids, expected_ids)

    def test_invalid_sort_and_order_return_400_naming_allowed_values(self):
        status, payload = self.call("GET", "/api/traces?sort=bogus")
        self.assertEqual(status, 400, payload)
        error = str(payload.get("error", "")).lower()
        self.assertIn("sort", error)
        for allowed in ("when", "duration", "tokens", "cost", "spans", "status"):
            self.assertIn(allowed, error)

        status, payload = self.call("GET", "/api/traces?order=sideways")
        self.assertEqual(status, 400, payload)
        error = str(payload.get("error", "")).lower()
        self.assertIn("order", error)
        self.assertIn("asc", error)
        self.assertIn("desc", error)

        status, payload = self.call("GET", "/api/traces?sort=bogus&order=bogus")
        self.assertEqual(status, 400, payload)
        status, payload = self.call("GET", "/api/traces?sort=when&order=desc")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["total"], 0)

    def test_invalid_from_and_to_return_400(self):
        for key in ("from", "to"):
            for raw in ("abc", "-1", "NaN", "inf"):
                with self.subTest(key=key, raw=raw):
                    status, payload = self.call("GET", f"/api/traces?{key}={raw}")
                    self.assertEqual(status, 400, payload)
                    error = str(payload.get("error", "")).lower()
                    self.assertIn("invalid", error)
                    self.assertIn(key, error)
        status, payload = self.call("GET", "/api/traces?from=0&to=0")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["total"], 0)

    def test_existing_filters_still_work_with_sorting(self):
        base = self._seed_sortable()
        self.seed_spans(
            _spans_for_trace("d" * 32, base + 4000, status="ok",
                             attributes={"playback.experiment": "e/1", "gen_ai.agent.name": "alpha"})
            + _spans_for_trace("e" * 32, base + 5000, status="ok",
                               attributes={"playback.replayed": True, "gen_ai.agent.name": "alpha"})
        )
        a, b, c = self.IDS["a"], self.IDS["b"], self.IDS["c"]
        d, e = "d" * 32, "e" * 32
        cases = (
            ("limit=100", 3, [c, b, a]),
            ("experiment=include&limit=100", 5, [e, d, c, b, a]),
            ("experiment=only&limit=100", 2, [e, d]),
            ("status=error&limit=100", 1, [b]),
            ("status=degraded&limit=100", 1, [c]),
            ("status=ok&limit=100", 1, [a]),
            ("agent=beta&limit=100", 1, [b]),
            ("agent=alpha&limit=100", 2, [c, a]),
            ("q=needle&limit=100", 1, [b]),
            ("q=hello&limit=100", 1, [a]),
            ("q=nomatch&limit=100", 0, []),
            ("agent=alpha&sort=duration&order=desc&limit=100", 2, [a, c]),
            ("status=degraded&sort=duration&order=asc&limit=100", 1, [c]),
        )
        for query, expected_total, expected_ids in cases:
            with self.subTest(query=query):
                total, ids = self._ids(query)
                self.assertEqual(total, expected_total)
                self.assertEqual(ids, expected_ids)


class CompareVerdict(_ServerCase):
    def test_compare_route_adds_verdict_and_keeps_compare_experiments_result(self):
        baseline_id, candidate_id = self.create_hero_pair()
        status, route_result = self.call("GET", f"/api/compare?a={baseline_id}&b={candidate_id}")
        self.assertEqual(status, 200, route_result)
        status, baseline = self.call("GET", f"/api/experiments/{baseline_id}")
        self.assertEqual(status, 200, baseline)
        status, candidate = self.call("GET", f"/api/experiments/{candidate_id}")
        self.assertEqual(status, 200, candidate)
        direct = compare_experiments(baseline, candidate)
        self.assertNotIn("verdict", direct)
        self.assertEqual(set(route_result), set(direct) | {"verdict"})
        self.assertEqual({key: value for key, value in route_result.items() if key != "verdict"}, direct)
        self.assertEqual(route_result["pairedItems"], 24)
        self.assertEqual(route_result["scorers"]["correct"]["verdict"], "regression")
        self.assertEqual(route_result["verdict"]["state"], "regression")
        self.assertEqual(route_result["verdict"]["headline"], "Don't ship: 8 of 24 cases got worse (p = 0.0078)")

    def test_compare_route_safe_pair_verdict(self):
        baseline = self.create_experiment("safe", [True] * 10, dataset_name="safe-ds")
        candidate = self.create_experiment("safe", [True] * 10, dataset_name="safe-ds")
        status, payload = self.call("GET", f"/api/compare?a={baseline['id']}&b={candidate['id']}")
        self.assertEqual(status, 200, payload)
        self.assertIn("verdict", payload)
        self.assertEqual(payload["verdict"]["state"], "safe")
        self.assertEqual(payload["verdict"]["headline"], "Safe to ship: no case got worse across 10 cases")

    def test_compare_route_insufficient_without_paired_items(self):
        baseline = self.create_experiment_with_items("nothing", [
            _comparison_item("left-1", "h1", True),
            _comparison_item("left-2", "h2", True),
        ])
        candidate = self.create_experiment_with_items("nothing", [
            _comparison_item("right-1", "h1", True),
            _comparison_item("right-2", "h2", True),
        ])
        status, payload = self.call("GET", f"/api/compare?a={baseline['id']}&b={candidate['id']}")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["pairedItems"], 0)
        self.assertIn("verdict", payload)
        self.assertEqual(payload["verdict"]["state"], "insufficient")
        self.assertEqual(payload["verdict"]["headline"],
                         "Nothing to compare: no items are shared by both experiments")

    def test_compare_missing_experiment_returns_404(self):
        status, payload = self.call("GET", "/api/compare?a=exp_0000000000&b=exp_1111111111")
        self.assertEqual(status, 404, payload)
        self.assertIn("error", payload)
        status, payload = self.call("GET", "/api/compare")
        self.assertEqual(status, 404, payload)


class DatasetEditing(_ServerCase):
    def dataset_path(self, name):
        return "/api/datasets/" + quote(name, safe="")

    def item_path(self, name, item_id):
        return self.dataset_path(name) + "/items/" + quote(item_id, safe="")

    def test_put_seed_and_post_merge_preserves_unsent_fields_and_creates_version(self):
        items = [
            {"id": "q1", "input": "hello", "expected": "world", "traceId": "t" * 32,
             "tags": ["one", "two"], "source": "trace", "note": "keep me", "recordError": "boom"},
            {"id": "q2", "input": "second", "expected": 42},
        ]
        status, v1 = self.call("PUT", self.dataset_path("ds"), {"items": items})
        self.assertEqual(status, 200, v1)
        self.assertEqual(v1["version"], 1)
        self.assertEqual(len(v1["items"]), 2)
        q1 = next(item for item in v1["items"] if item["id"] == "q1")
        self.assertEqual(q1["input"], "hello")
        self.assertEqual(q1["expected"], "world")
        self.assertEqual(q1["traceId"], "t" * 32)
        self.assertEqual(q1["tags"], ["one", "two"])
        self.assertEqual(q1["source"], "trace")
        self.assertEqual(q1["note"], "keep me")
        self.assertEqual(q1["recordError"], "boom")
        old_hash = q1["hash"]

        status, v2 = self.call("POST", self.dataset_path("ds") + "/items",
                               {"items": [{"id": "q1", "expected": "updated"}]})
        self.assertEqual(status, 200, v2)
        self.assertEqual(v2["version"], 2)
        self.assertNotEqual(v2["hash"], v1["hash"])
        q1_new = next(item for item in v2["items"] if item["id"] == "q1")
        self.assertEqual(q1_new["expected"], "updated")
        self.assertEqual(q1_new["input"], "hello")
        self.assertEqual(q1_new["traceId"], "t" * 32)
        self.assertEqual(q1_new["tags"], ["one", "two"])
        self.assertEqual(q1_new["source"], "trace")
        self.assertEqual(q1_new["note"], "keep me")
        self.assertEqual(q1_new["recordError"], "boom")
        self.assertNotEqual(q1_new["hash"], old_hash)
        q2_old = next(item for item in v1["items"] if item["id"] == "q2")
        q2_new = next(item for item in v2["items"] if item["id"] == "q2")
        self.assertEqual(q2_new, q2_old)
        status, fetched = self.call("GET", self.dataset_path("ds"))
        self.assertEqual(status, 200, fetched)
        self.assertEqual(fetched["version"], 2)
        self.assertEqual(fetched["versions"], [1, 2])
        self.assertEqual(fetched["items"], v2["items"])

    def test_editing_input_creates_new_version_and_changes_hash(self):
        status, v1 = self.call("PUT", self.dataset_path("edit-ds"), {"items": [
            {"id": "q1", "input": "old input", "expected": "ans", "traceId": "u" * 32, "note": "n"},
        ]})
        self.assertEqual(status, 200, v1)
        old_item = v1["items"][0]
        status, v2 = self.call("POST", self.dataset_path("edit-ds") + "/items",
                               {"items": [{"id": "q1", "input": "new input"}]})
        self.assertEqual(status, 200, v2)
        self.assertEqual(v2["version"], 2)
        self.assertNotEqual(v2["hash"], v1["hash"])
        item = v2["items"][0]
        self.assertEqual(item["input"], "new input")
        self.assertEqual(item["expected"], "ans")
        self.assertEqual(item["traceId"], "u" * 32)
        self.assertEqual(item["note"], "n")
        self.assertNotEqual(item["hash"], old_item["hash"])
        status, fetched = self.call("GET", self.dataset_path("edit-ds"))
        self.assertEqual(status, 200, fetched)
        self.assertEqual(fetched["version"], 2)
        self.assertEqual(fetched["versions"], [1, 2])

    def test_adding_item_creates_new_version(self):
        status, v1 = self.call("PUT", self.dataset_path("add-ds"),
                               {"items": [{"id": "q1", "input": "one", "expected": "1"}]})
        self.assertEqual(status, 200, v1)
        self.assertEqual(v1["version"], 1)
        status, v2 = self.call("POST", self.dataset_path("add-ds") + "/items",
                               {"items": [{"id": "q2", "input": "two", "expected": "2"}]})
        self.assertEqual(status, 200, v2)
        self.assertEqual(v2["version"], 2)
        self.assertEqual({item["id"] for item in v2["items"]}, {"q1", "q2"})
        status, v3 = self.call("POST", self.dataset_path("add-ds") + "/items",
                               {"items": [{"input": "auto id"}]})
        self.assertEqual(status, 200, v3)
        self.assertEqual(v3["version"], 3)
        self.assertEqual(len(v3["items"]), 3)
        auto = next(item for item in v3["items"] if item["input"] == "auto id")
        self.assertTrue(auto["id"].startswith("item-"))

    def test_delete_removes_item_returns_new_version_and_preserves_remaining_fields(self):
        status, v1 = self.call("PUT", self.dataset_path("rem-ds"), {"items": [
            {"id": "q1", "input": "one", "expected": "1", "traceId": "t1", "tags": ["a"], "note": "n1"},
            {"id": "q2", "input": "two", "expected": "2", "traceId": "t2", "tags": ["b"],
             "note": "n2", "source": "trace"},
        ]})
        self.assertEqual(status, 200, v1)
        old_hash = v1["hash"]
        status, v2 = self.call("DELETE", self.item_path("rem-ds", "q1"))
        self.assertEqual(status, 200, v2)
        self.assertEqual(v2["version"], 2)
        self.assertNotEqual(v2["hash"], old_hash)
        self.assertEqual([item["id"] for item in v2["items"]], ["q2"])
        remaining = v2["items"][0]
        self.assertEqual(remaining["input"], "two")
        self.assertEqual(remaining["expected"], "2")
        self.assertEqual(remaining["traceId"], "t2")
        self.assertEqual(remaining["tags"], ["b"])
        self.assertEqual(remaining["note"], "n2")
        self.assertEqual(remaining["source"], "trace")
        status, fetched = self.call("GET", self.dataset_path("rem-ds"))
        self.assertEqual(status, 200, fetched)
        self.assertEqual(fetched["version"], 2)
        self.assertEqual(fetched["versions"], [1, 2])
        self.assertEqual(fetched["items"], v2["items"])
        status, old = self.call("GET", self.dataset_path("rem-ds") + "?version=1")
        self.assertEqual(status, 200, old)
        self.assertEqual({item["id"] for item in old["items"]}, {"q1", "q2"})

    def test_delete_last_item_returns_empty_new_version(self):
        status, v1 = self.call("PUT", self.dataset_path("last-ds"),
                               {"items": [{"id": "only", "input": "x", "expected": "y", "traceId": "z" * 32}]})
        self.assertEqual(status, 200, v1)
        status, v2 = self.call("DELETE", self.item_path("last-ds", "only"))
        self.assertEqual(status, 200, v2)
        self.assertEqual(v2["version"], 2)
        self.assertEqual(v2["items"], [])
        self.assertNotEqual(v2["hash"], v1["hash"])
        status, fetched = self.call("GET", self.dataset_path("last-ds"))
        self.assertEqual(status, 200, fetched)
        self.assertEqual(fetched["version"], 2)
        self.assertEqual(fetched["items"], [])
        status, again = self.call("DELETE", self.item_path("last-ds", "only"))
        self.assertEqual(status, 404, again)

    def test_delete_unknown_dataset_or_item_route_returns_404(self):
        status, payload = self.call("DELETE", self.item_path("missing-ds", "q1"))
        self.assertEqual(status, 404, payload)
        self.assertIn("dataset not found", str(payload.get("error", "")).lower())

        status, v1 = self.call("PUT", self.dataset_path("known-ds"),
                               {"items": [{"id": "q1", "input": "x"}]})
        self.assertEqual(status, 200, v1)
        status, payload = self.call("DELETE", self.item_path("known-ds", "missing"))
        self.assertEqual(status, 404, payload)
        error = str(payload.get("error", "")).lower()
        self.assertIn("item not found", error)
        self.assertIn("missing", error)
        status, fetched = self.call("GET", self.dataset_path("known-ds"))
        self.assertEqual(status, 200, fetched)
        self.assertEqual(fetched["version"], 1)
        self.assertEqual(fetched["versions"], [1])
        self.assertEqual(len(fetched["items"]), 1)

    def test_remove_item_function_versioning_and_dataset_errors(self):
        try:
            datasets = importlib.import_module("playback.server.datasets")
        except ImportError as exc:
            self.fail(f"playback.server.datasets is missing: {exc}")
        self.assertTrue(hasattr(datasets, "remove_item"), "playback.server.datasets.remove_item is missing")
        from playback.server.store import Store
        store = Store(None)
        self.addCleanup(store.close)
        with self.assertRaises(datasets.DatasetError):
            datasets.remove_item(store, "missing", "q1")
        datasets.put_dataset(store, "ds", [
            {"id": "q1", "input": "a", "expected": "b", "traceId": "t"},
            {"id": "q2", "input": "c"},
        ])
        with self.assertRaises(datasets.DatasetError):
            datasets.remove_item(store, "ds", "nope")
        removed = datasets.remove_item(store, "ds", "q2")
        self.assertEqual(removed["version"], 2)
        self.assertEqual([item["id"] for item in removed["items"]], ["q1"])
        self.assertEqual(removed["items"][0]["traceId"], "t")
        last = datasets.remove_item(store, "ds", "q1")
        self.assertEqual(last["version"], 3)
        self.assertEqual(last["items"], [])

    def test_edited_input_is_excluded_from_comparison(self):
        status, v1 = self.call("PUT", self.dataset_path("comp-ds"), {"items": [
            {"id": "q1", "input": "original question", "expected": "ans"},
            {"id": "q2", "input": "stable question", "expected": "ans2"},
        ]})
        self.assertEqual(status, 200, v1)
        q1_old_hash = next(item for item in v1["items"] if item["id"] == "q1")["hash"]
        q2_hash = next(item for item in v1["items"] if item["id"] == "q2")["hash"]
        status, v2 = self.call("POST", self.dataset_path("comp-ds") + "/items",
                               {"items": [{"id": "q1", "input": "edited question"}]})
        self.assertEqual(status, 200, v2)
        q1_new_hash = next(item for item in v2["items"] if item["id"] == "q1")["hash"]
        self.assertNotEqual(q1_new_hash, q1_old_hash)
        baseline = self.create_experiment_with_items("compare-edit", [
            _comparison_item("q1", q1_old_hash, True),
            _comparison_item("q2", q2_hash, True),
        ])
        candidate = self.create_experiment_with_items("compare-edit", [
            _comparison_item("q1", q1_new_hash, True),
            _comparison_item("q2", q2_hash, True),
        ])
        status, result = self.call("GET", f"/api/compare?a={baseline['id']}&b={candidate['id']}")
        self.assertEqual(status, 200, result)
        self.assertEqual(result["pairedItems"], 1)
        self.assertEqual(result["excluded"], [{"itemId": "q1", "reason": "item content changed"}])
        self.assertEqual(result["scorers"]["correct"]["pairs"], 1)

    def test_wrong_method_and_unknown_routes_stay_404(self):
        status, v1 = self.call("PUT", self.dataset_path("route-ds"),
                               {"items": [{"id": "q1", "input": "x"}]})
        self.assertEqual(status, 200, v1)
        for method, path in (
            ("PUT", "/api/datasets/route-ds/items/q1"),
            ("GET", "/api/datasets/route-ds/items/q1"),
            ("DELETE", "/api/datasets/route-ds"),
        ):
            with self.subTest(method=method, path=path):
                status, payload = self.call(method, path)
                self.assertEqual(status, 404, payload)
                self.assertIn("error", payload)

    def test_delete_decodes_url_encoded_dataset_and_item_ids(self):
        name, item_id = "my ds", "q 1"
        status, v1 = self.call("PUT", self.dataset_path(name), {
            "items": [{"id": item_id, "input": "x", "traceId": "t" * 32}],
        })
        self.assertEqual(status, 200, v1)
        self.assertEqual(v1["items"][0]["id"], item_id)
        status, v2 = self.call("DELETE", self.item_path(name, item_id))
        self.assertEqual(status, 200, v2)
        self.assertEqual(v2["version"], 2)
        self.assertEqual(v2["items"], [])


class AuthRequired(_ServerCase):
    API_KEY = "sekret"

    def test_new_routes_require_api_key(self):
        routes = (
            ("GET", "/api/overview"),
            ("GET", "/api/pulse?since=0"),
            ("GET", "/api/traces?limit=1"),
            ("GET", "/api/compare?a=exp_0000000000&b=exp_1111111111"),
            ("DELETE", "/api/datasets/auth-ds/items/q1"),
        )
        for method, path in routes:
            with self.subTest(method=method, path=path):
                status, payload = self.call(method, path)
                self.assertEqual(status, 401, payload)
                self.assertEqual(payload, {"error": "missing or invalid x-playback-key"})

    def test_new_routes_succeed_with_api_key(self):
        headers = {"x-playback-key": "sekret"}
        status, dataset = self.call("PUT", "/api/datasets/auth-ds",
                                    {"items": [{"id": "q1", "input": "x"}]}, headers=headers)
        self.assertEqual(status, 200, dataset)
        body = {"name": "auth", "datasetName": "d", "scorers": ["correct"], "items": []}
        status, baseline = self.call("POST", "/api/experiments", body, headers=headers)
        self.assertEqual(status, 200, baseline)
        status, candidate = self.call("POST", "/api/experiments", body, headers=headers)
        self.assertEqual(status, 200, candidate)
        status, overview = self.call("GET", "/api/overview", headers=headers)
        self.assertEqual(status, 200, overview)
        self.assertEqual(set(overview), {"stats", "range", "series", "latestComparison", "openAlerts", "latestMs"})
        status, pulse = self.call("GET", "/api/pulse?since=0", headers=headers)
        self.assertEqual(status, 200, pulse)
        self.assertEqual(set(pulse), {"newTraces", "newAlerts", "latestMs"})
        status, traces = self.call("GET", "/api/traces?limit=1", headers=headers)
        self.assertEqual(status, 200, traces)
        self.assertEqual(set(traces), {"total", "traces"})
        status, comparison = self.call(
            "GET", f"/api/compare?a={baseline['id']}&b={candidate['id']}", headers=headers)
        self.assertEqual(status, 200, comparison)
        self.assertIn("verdict", comparison)
        self.assertEqual(comparison["verdict"]["state"], "insufficient")
        status, deleted = self.call("DELETE", "/api/datasets/auth-ds/items/q1", headers=headers)
        self.assertEqual(status, 200, deleted)
        self.assertEqual(deleted["version"], 2)
        self.assertEqual(deleted["items"], [])


if __name__ == "__main__":
    unittest.main()
