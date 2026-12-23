"""Spec 27 monitor delivery tests: alerts are logged only, never posted to a webhook."""
from __future__ import annotations

import contextlib
import inspect
import io
import os
import re
import unittest
from pathlib import Path
from unittest import mock

from playback.server import monitors, start_server

WEBHOOK_ENV = "PLAYBACK_SLACK_WEBHOOK"
HOOK_URL = "https://hooks.example.invalid/T000/B000/XXXXXXXX"
DIGEST_ONE = "*playback digest* - 1 new alert(s)\n- [critical] alpha: 20% of the last 20 runs failed"


def _monitor_summaries(total=30, recent_errors=4):
    base = 1_700_000_000_000
    rows = []
    for index in range(total):
        status = "error" if index >= total - recent_errors else "ok"
        rows.append({
            "traceId": f"{index:032x}",
            "name": "agent.run",
            "service": "test",
            "agent": "alpha",
            "startMs": base + index * 1000.0,
            "endMs": base + index * 1000.0 + 100.0,
            "durationMs": 100.0,
            "status": status,
            "toolErrors": 0,
            "inputTokens": 10,
            "outputTokens": 10,
            "costUsd": 0.0,
            "experiment": None,
            "replayed": False,
        })
    return rows


class _NetworkTrap:
    def __init__(self):
        self.calls = []
        self._patches = []

    def __enter__(self):
        for target in ("urllib.request.urlopen", "socket.create_connection", "socket.socket"):
            patch = mock.patch(target, side_effect=self._fail_for(target))
            patch.start()
            self._patches.append(patch)
        return self

    def __exit__(self, *exc):
        for patch in reversed(self._patches):
            patch.stop()
        return False

    def _fail_for(self, target):
        def fail(*args, **kwargs):
            self.calls.append((target, args, kwargs))
            raise AssertionError(f"unexpected network call through {target}")
        return fail


class _EnvSpy(dict):
    def __init__(self, data, reads):
        super().__init__(data)
        self.reads = reads

    def get(self, key, default=None):
        self.reads.append(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.reads.append(key)
        return super().__getitem__(key)

    def __contains__(self, key):
        self.reads.append(key)
        return super().__contains__(key)


class DeliverTests(unittest.TestCase):
    def test_deliver_empty_does_not_log_or_use_network(self):
        logs = []
        with mock.patch.dict(os.environ, {WEBHOOK_ENV: HOOK_URL}, clear=False):
            with _NetworkTrap() as trap:
                monitors.deliver([], log=logs.append)
        self.assertEqual(logs, [])
        self.assertEqual(trap.calls, [])
        with mock.patch.dict(os.environ, {WEBHOOK_ENV: HOOK_URL}, clear=False):
            with _NetworkTrap() as trap, contextlib.redirect_stdout(io.StringIO()) as out:
                monitors.deliver([])
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(trap.calls, [])

    def test_deliver_with_webhook_env_logs_digest_without_network_or_env_read(self):
        alerts = [
            {"severity": "critical", "message": "alpha: 20% of the last 20 runs failed"},
            {"severity": "warning", "message": "beta: latency distribution drifted from baseline (PSI 0.42)"},
        ]
        expected = (
            "*playback digest* - 2 new alert(s)\n"
            "- [critical] alpha: 20% of the last 20 runs failed\n"
            "- [warning] beta: latency distribution drifted from baseline (PSI 0.42)"
        )
        logs = []
        reads = []
        with mock.patch.dict(os.environ, {WEBHOOK_ENV: HOOK_URL}, clear=False):
            with _NetworkTrap() as trap:
                spy = _EnvSpy(dict(os.environ), reads)
                with mock.patch.object(os, "environ", spy):
                    monitors.deliver(alerts, log=logs.append)
        self.assertEqual(trap.calls, [])
        self.assertEqual(reads, [])
        self.assertEqual(logs, [expected])

    def test_deliver_signature_and_default_print(self):
        signature = inspect.signature(monitors.deliver)
        self.assertEqual(list(signature.parameters), ["alerts", "log"])
        self.assertIs(signature.parameters["log"].default, print)
        alerts = [{"severity": "critical", "message": "alpha: 20% of the last 20 runs failed"}]
        with mock.patch.dict(os.environ, {WEBHOOK_ENV: HOOK_URL}, clear=False):
            with _NetworkTrap() as trap, contextlib.redirect_stdout(io.StringIO()) as out:
                monitors.deliver(alerts)
        self.assertEqual(trap.calls, [])
        self.assertEqual(out.getvalue().strip(), DIGEST_ONE)

    def test_monitors_source_ignores_webhook_and_drops_network_imports(self):
        source = Path(monitors.__file__).read_text(encoding="utf-8")
        self.assertTrue(WEBHOOK_ENV not in source, "monitors.py still names the removed webhook setting")
        self.assertTrue("slack" not in source.lower(), "monitors.py still mentions Slack")
        self.assertTrue("urllib" not in source, "monitors.py still imports or references urllib")
        self.assertTrue("urlopen" not in source, "monitors.py still calls urlopen")
        self.assertTrue(
            re.search(r"(?m)^\s*(?:import|from)\s+os\b", source) is None,
            "monitors.py still imports os",
        )
        self.assertTrue(
            re.search(r"(?m)^\s*(?:import|from)\s+json\b", source) is None,
            "monitors.py still imports json",
        )


class MonitorContractTests(unittest.TestCase):
    def test_defaults_unchanged(self):
        self.assertEqual(monitors.DEFAULTS, {
            "window": 20,
            "min_baseline": 10,
            "error_rate": 0.10,
            "tool_error_rate": 0.15,
            "psi_warn": 0.10,
            "psi_alert": 0.25,
            "outlier_factor": 1.5,
            "outlier_min": 2,
        })

    def test_run_checks_still_reports_error_rate_alert(self):
        self.assertEqual(monitors.run_checks([]), [])
        alerts = monitors.run_checks(_monitor_summaries())
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert["key"], "error-rate:alpha")
        self.assertEqual(alert["fingerprint"], f"{29:032x}")
        self.assertEqual(alert["type"], "error-rate")
        self.assertEqual(alert["severity"], "critical")
        self.assertEqual(alert["group"], "alpha")
        self.assertEqual(alert["message"], "alpha: 20% of the last 20 runs failed")
        self.assertAlmostEqual(alert["value"], 0.2)
        self.assertEqual(alert["traces"], [f"{index:032x}" for index in range(26, 30)])

    def test_run_checks_error_rate_threshold_boundary(self):
        at_limit = monitors.run_checks(_monitor_summaries(total=30, recent_errors=2))
        self.assertEqual(at_limit, [], "2 of 20 errors is exactly the 10% limit and must not alert")
        over_limit = monitors.run_checks(_monitor_summaries(total=30, recent_errors=3))
        self.assertEqual(len(over_limit), 1)
        self.assertEqual(over_limit[0]["type"], "error-rate")
        self.assertAlmostEqual(over_limit[0]["value"], 0.15)

    def test_run_checks_minimum_runs_boundary(self):
        below = monitors.run_checks(_monitor_summaries(total=29, recent_errors=4))
        self.assertEqual(below, [], "29 runs leaves a 9-run baseline, one under min_baseline")
        at_minimum = monitors.run_checks(_monitor_summaries(total=30, recent_errors=4))
        self.assertEqual(len(at_minimum), 1)
        self.assertEqual(at_minimum[0]["type"], "error-rate")


class MonitorPassDeliveryTests(unittest.TestCase):
    def test_monitor_pass_with_webhook_env_stores_alerts_and_logs_without_network(self):
        srv = start_server(port=0, data_dir=None, quiet=True, monitor_interval=0)
        self.addCleanup(srv.close)
        logs = []
        srv.app.log = logs.append
        srv.app.summaries.update({row["traceId"]: row for row in _monitor_summaries()})
        with mock.patch.dict(os.environ, {WEBHOOK_ENV: HOOK_URL}, clear=False):
            with _NetworkTrap() as trap:
                fresh = srv.check_monitors()
        self.assertEqual(len(fresh), 1)
        self.assertEqual(len(srv.store.db["alerts"]), 1)
        stored = srv.store.db["alerts"][0]
        self.assertEqual(stored["type"], "error-rate")
        self.assertEqual(stored["severity"], "critical")
        self.assertEqual(stored["group"], "alpha")
        self.assertAlmostEqual(stored["value"], 0.2)
        self.assertEqual(trap.calls, [])
        self.assertEqual(logs, [DIGEST_ONE])


if __name__ == "__main__":
    unittest.main()
