"""Smoke-test the local dashboard REST routes and, when available, its accessibility.

Starts an in-process server on a free loopback port with a temporary data directory, seeds
production traces, one rich trace, a dataset and a regressing experiment pair, validates every
route the dashboard page calls, then runs pa11y when installed. Stdlib only; exits 0 on success.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from playback.otlp import encode_spans  # noqa: E402
from playback.server import start_server  # noqa: E402

PA11Y_TIMEOUT = 120
MODEL_TRACE_ID = "a" * 32
EXPECTED_HEADLINE = "Don't ship: 8 of 24 cases got worse (p = 0.0078)"


class SmokeError(Exception):
    """Report a failed smoke expectation."""


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeError(message)


def _http(url: str, method: str = "GET", body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"content-type": "application/json"}
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read()
            content_type = response.headers.get("content-type", "")
            if "json" in content_type:
                return response.status, json.loads(raw) if raw else None
            return response.status, raw.decode("utf-8", "replace")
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


def _span(trace_id: str, span_id: str, parent: str | None, name: str, start_ms: float,
          duration_ms: float, attributes: dict, status: str = "ok", kind: str = "internal") -> dict:
    return {
        "traceId": trace_id, "spanId": span_id, "parentSpanId": parent, "name": name, "kind": kind,
        "startMs": float(start_ms), "endMs": float(start_ms + duration_ms),
        "attributes": attributes, "events": [],
        "status": {"code": status, "message": "upstream failed" if status == "error" else ""},
    }


def _production_spans(now_ms: float) -> list[dict]:
    spans = []
    total, errors = 32, 4
    window = 20 * 3_600_000 / total
    for index in range(total):
        trace_id = f"{0x1000 + index:032x}"
        start_ms = now_ms - (total - index) * window
        status = "error" if index >= total - errors else "ok"
        attributes = {
            "gen_ai.agent.name": "smoke",
            "playback.input": f"question {index}",
            "playback.output": f"answer {index}",
            "gen_ai.usage.input_tokens": 10 + index,
            "gen_ai.usage.output_tokens": 5 + index,
            "playback.cost_usd": 0.001 * (index + 1),
        }
        spans.append(_span(trace_id, "root", None, "agent.run", start_ms, 100 + index * 5, attributes, status))
    return spans


def _rich_spans(base_ms: float) -> list[dict]:
    messages_in = json.dumps([
        {"role": "system", "content": "You are a refund desk."},
        {"role": "user", "content": "Where is order TS-10007?"},
    ])
    messages_out = json.dumps([{"role": "assistant", "content": "Order TS-10007 is shipped."}])
    tool_args = json.dumps({"order_id": "TS-10007"})
    tool_result = json.dumps({"order_id": "TS-10007", "status": "shipped"})
    fixture = json.dumps({
        "method": "GET", "url": "http://shop.example/orders/TS-10007",
        "request": {"headers": {}, "body": ""},
        "response": {"status": 200, "reason": "OK", "headers": {}, "bodyEncoding": "utf8",
                     "body": "{\"status\": \"shipped\"}"},
    })
    return [
        _span(MODEL_TRACE_ID, "root", None, "refund.handle", base_ms, 1200, {
            "playback.input": "Where is order TS-10007?", "playback.output": "Order TS-10007 is shipped.",
        }),
        _span(MODEL_TRACE_ID, "model", "root", "chat claude-haiku-5-5", base_ms + 100, 800, {
            "gen_ai.operation.name": "chat", "gen_ai.request.model": "claude-haiku-5-5",
            "gen_ai.response.model": "claude-haiku-5-5", "gen_ai.usage.input_tokens": 100,
            "gen_ai.usage.output_tokens": 50, "playback.cost_usd": 0.01,
            "gen_ai.input.messages": messages_in, "gen_ai.output.messages": messages_out,
        }, kind="client"),
        _span(MODEL_TRACE_ID, "tool", "root", "tool lookup_order", base_ms + 200, 100, {
            "gen_ai.tool.name": "lookup_order", "gen_ai.tool.call.arguments": tool_args,
            "gen_ai.tool.call.result": tool_result,
        }),
        _span(MODEL_TRACE_ID, "http", "tool", "GET /orders/TS-10007", base_ms + 220, 50, {
            "http.request.method": "GET", "playback.fixture": fixture,
        }, kind="client"),
    ]


def _comparison_item(item_id: str, item_hash: str, passed: bool, trace_id: str | None = None) -> dict:
    return {
        "itemId": item_id, "itemHash": item_hash, "input": f"input-{item_id}", "expected": None,
        "trials": [{
            "output": f"output-{item_id}", "error": None, "traceId": trace_id, "latencyMs": 10,
            "inputTokens": 5, "outputTokens": 5, "costUsd": 0.0,
            "scores": {"correct": {"pass": bool(passed), "score": 1.0 if passed else 0.0, "reason": ""}},
        }],
    }


def _call(base: str, method: str, path: str, body=None, expected_status: int = 200):
    status, payload = _http(base + path, method, body)
    _expect(status == expected_status, f"{method} {path} returned {status}, expected {expected_status}: {payload}")
    return payload


def _seed(base: str) -> tuple[str, str]:
    now_ms = time.time() * 1000
    _call(base, "POST", "/v1/traces", encode_spans(_production_spans(now_ms), "smoke"))
    _call(base, "POST", "/v1/traces", encode_spans(_rich_spans(now_ms - 5000), "smoke-svc"))
    _call(base, "PUT", "/api/datasets/smoke-ds", {"items": [{
        "id": "q1", "input": "hello", "expected": "world", "traceId": MODEL_TRACE_ID,
    }]})
    baseline_items = [_comparison_item(f"i{index:02d}", f"h{index:02d}", True) for index in range(24)]
    candidate_items = [
        _comparison_item(f"i{index:02d}", f"h{index:02d}", index >= 8,
                         MODEL_TRACE_ID if index < 8 and index == 0 else None)
        for index in range(24)
    ]
    baseline = _call(base, "POST", "/api/experiments", {
        "name": "smoke", "datasetName": "smoke-ds", "scorers": ["correct"], "items": baseline_items,
    })
    candidate = _call(base, "POST", "/api/experiments", {
        "name": "smoke", "datasetName": "smoke-ds", "scorers": ["correct"], "items": candidate_items,
    })
    return baseline["id"], candidate["id"]


def _check_overview(base: str) -> None:
    stats = _call(base, "GET", "/api/stats")
    stats_keys = {"traces", "last24h", "errorRate", "degradedRate", "toolErrors", "p50Ms", "p95Ms",
                  "costUsd", "tokens", "alerts", "experiments"}
    _expect(set(stats) == stats_keys, f"/api/stats keys changed: {sorted(stats)}")
    overview = _call(base, "GET", "/api/overview?range=24h")
    _expect(set(overview) == {"stats", "range", "series", "latestComparison", "openAlerts", "latestMs"},
            f"/api/overview keys changed: {sorted(overview)}")
    _expect(overview["range"] == "24h", "overview default range is not 24h")
    _expect(len(overview["series"]["points"]) == 24, "overview 24h series must have 24 points")
    latest = overview["latestComparison"]
    _expect(latest is not None, "overview latestComparison is null")
    _expect(latest["verdict"]["state"] == "regression", "overview verdict state is not regression")
    _expect(latest["verdict"]["headline"] == EXPECTED_HEADLINE, "overview hero headline mismatch")
    _expect(set(overview["openAlerts"]) == {"count", "latest"}, "overview openAlerts shape changed")
    _expect(overview["latestMs"] > 0, "overview latestMs should be positive")
    for range_name, count in (("7d", 28), ("30d", 30), ("all", 30)):
        data = _call(base, "GET", f"/api/overview?range={range_name}")
        _expect(len(data["series"]["points"]) == count, f"overview {range_name} must have {count} points")


def _check_pulse_and_traces(base: str) -> None:
    pulse = _call(base, "GET", "/api/pulse?since=0")
    _expect(set(pulse) == {"newTraces", "newAlerts", "latestMs"}, f"/api/pulse keys changed: {sorted(pulse)}")
    _expect(pulse["newTraces"] >= 32, "pulse should count seeded production traces")
    invalid = _call(base, "GET", "/api/pulse?since=nope", expected_status=400)
    _expect("since" in str(invalid.get("error", "")).lower(), "invalid pulse since must name the problem")
    recent = int(time.time() * 1000) - 3_600_000
    bounded = _call(base, "GET", f"/api/traces?from={recent}&limit=100")
    _expect(all(trace["startMs"] >= recent for trace in bounded["traces"]), "traces from bound not applied")
    by_duration = _call(base, "GET", "/api/traces?limit=5&sort=duration&order=desc")
    durations = [trace["durationMs"] for trace in by_duration["traces"]]
    _expect(durations == sorted(durations, reverse=True), "traces duration sort is not descending")
    by_when = _call(base, "GET", "/api/traces?limit=100&sort=when&order=asc")
    starts = [trace["startMs"] for trace in by_when["traces"]]
    _expect(starts == sorted(starts), "traces when sort is not ascending")
    errors = _call(base, "GET", "/api/traces?status=error&limit=100")
    _expect(errors["traces"] and all(t["status"] == "error" for t in errors["traces"]),
            "traces status filter should return only errors")
    for query in ("sort=bogus", "from=nope"):
        _call(base, "GET", f"/api/traces?{query}", expected_status=400)


def _check_trace_routes(base: str) -> None:
    detail = _call(base, "GET", f"/api/traces/{MODEL_TRACE_ID}")
    _expect({"summary", "spans"} <= set(detail), f"/api/traces/<id> keys changed: {sorted(detail)}")
    _expect(detail["summary"]["traceId"] == MODEL_TRACE_ID and len(detail["spans"]) == 4,
            "rich trace detail shape mismatch")
    fixtures = _call(base, "GET", f"/api/traces/{MODEL_TRACE_ID}/fixtures")
    _expect({"fixtures", "toolFixtures"} <= set(fixtures), "fixtures route keys changed")
    _expect(len(fixtures["fixtures"]) == 1 and fixtures["fixtures"][0]["response"]["status"] == 200,
            "rich trace HTTP fixture missing")


def _check_datasets(base: str) -> None:
    listing = _call(base, "GET", "/api/datasets")
    _expect(any(d["name"] == "smoke-ds" for d in listing["datasets"]), "seeded dataset missing from list")
    first = _call(base, "GET", "/api/datasets/smoke-ds")
    _expect(first["version"] == 1 and first["items"][0].get("traceId") == MODEL_TRACE_ID,
            "seeded dataset version/fixture link mismatch")
    added = _call(base, "POST", "/api/datasets/smoke-ds/items",
                  {"items": [{"id": "q2", "input": "second", "expected": "value"}]})
    _expect(added["version"] == 2, "adding a dataset item must create version 2")
    edited = _call(base, "POST", "/api/datasets/smoke-ds/items",
                   {"items": [{"id": "q1", "input": "hello", "expected": "updated"}]})
    _expect(edited["version"] == 3, "editing expected must create version 3")
    q1 = next(item for item in edited["items"] if item["id"] == "q1")
    _expect(q1["expected"] == "updated" and q1.get("traceId") == MODEL_TRACE_ID,
            "editing expected must keep the trace id and other fields")
    removed = _call(base, "DELETE", "/api/datasets/smoke-ds/items/q2")
    _expect(removed["version"] == 4 and [i["id"] for i in removed["items"]] == ["q1"],
            "deleting a dataset item must create version 4 without q2")
    fetched = _call(base, "GET", "/api/datasets/smoke-ds")
    _expect(fetched["version"] == 4 and [i["id"] for i in fetched["items"]] == ["q1"],
            "dataset GET does not reflect deletion")
    _call(base, "DELETE", "/api/datasets/smoke-ds/items/q2", expected_status=404)


def _check_experiments_and_alerts(base: str, baseline_id: str, candidate_id: str) -> None:
    experiments = _call(base, "GET", "/api/experiments")
    _expect(len(experiments["experiments"]) == 2, "/api/experiments should list both experiments")
    detail = _call(base, "GET", f"/api/experiments/{candidate_id}")
    _expect(detail["id"] == candidate_id and len(detail["items"]) == 24, "experiment detail shape mismatch")
    comparison = _call(base, "GET", f"/api/compare?a={baseline_id}&b={candidate_id}")
    _expect(comparison["verdict"]["state"] == "regression", "compare verdict is not regression")
    _expect(comparison["verdict"]["headline"] == EXPECTED_HEADLINE, "compare hero headline mismatch")
    checked = _call(base, "POST", "/api/monitors/check", {})
    _expect(isinstance(checked.get("new"), list) and checked["new"], "monitor check should record an alert")
    alerts = _call(base, "GET", "/api/alerts")
    _expect(len(alerts["alerts"]) >= 1, "/api/alerts should list the recorded alert")
    timestamps = [alert["ts"] for alert in alerts["alerts"]]
    _expect(timestamps == sorted(timestamps, reverse=True), "/api/alerts must be newest first")
    suggestions = _call(base, "GET", "/api/suggestions")
    _expect(isinstance(suggestions.get("suggestions"), list), "/api/suggestions shape changed")


def _validate_routes(base: str, baseline_id: str, candidate_id: str) -> None:
    status, html = _http(base + "/")
    _expect(status == 200 and isinstance(html, str) and 'id="app"' in html and "<title>Playback</title>" in html,
            "dashboard HTML did not load")
    health = _call(base, "GET", "/api/health")
    _expect(health.get("ok") is True and "traces" in health, "/api/health shape changed")
    _check_overview(base)
    _check_pulse_and_traces(base)
    _check_trace_routes(base)
    _check_datasets(base)
    _check_experiments_and_alerts(base, baseline_id, candidate_id)
    missing = _call(base, "GET", "/api/this-route-does-not-exist", expected_status=404)
    _expect("error" in missing, "unknown routes must return an error object")


def _check_accessibility(base: str, baseline_id: str, candidate_id: str) -> bool:
    pa11y = shutil.which("pa11y")
    if not pa11y:
        print("dashboard_smoke: pa11y not installed; accessibility checks skipped")
        return True
    routes = [
        "/overview", "/traces", f"/trace/{MODEL_TRACE_ID}", "/datasets",
        f"/compare/{baseline_id}/{candidate_id}", "/alerts",
    ]
    for theme in ("light", "dark"):
        for route in routes:
            url = f"{base}/?theme={theme}#{route}"
            try:
                result = subprocess.run(
                    [pa11y, "--standard", "WCAG2AA", "--threshold", "0", url],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    encoding="utf-8", errors="replace", timeout=PA11Y_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                print(f"dashboard_smoke: pa11y timed out on {url}", file=sys.stderr)
                return False
            if result.returncode != 0:
                print(f"dashboard_smoke: pa11y failed on {url}: {(result.stdout + result.stderr).strip()}",
                      file=sys.stderr)
                return False
    return True


def main() -> int:
    """Run the dashboard route smoke checks and optional accessibility checks.

    Returns:
        Process exit code: 0 when every check passes, 1 on the first failure.
    """
    with tempfile.TemporaryDirectory() as directory:
        handle = start_server(port=0, data_dir=directory, quiet=True, monitor_interval=0)
        try:
            base = handle.url
            baseline_id, candidate_id = _seed(base)
            _validate_routes(base, baseline_id, candidate_id)
            if not _check_accessibility(base, baseline_id, candidate_id):
                return 1
        except Exception as error:  # report one concise smoke failure
            print(f"dashboard_smoke: {error}", file=sys.stderr)
            return 1
        finally:
            handle.close()
    print("dashboard_smoke: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
