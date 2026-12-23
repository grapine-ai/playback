"""Contract tests for internal symbols imported by the closed cloud app."""
from __future__ import annotations

import importlib
import unittest

CLOUD_SURFACE = {
    "playback.pricing": [],
    "playback.compare": ["compare_experiments", "item_passed", "summarize_experiment"],
    "playback.fixtures": [
        "fixtures_from_spans",
        "tool_fixtures_from_spans",
        "SECRET_BODY_KEYS",
        "fixture_key",
        "tool_key",
    ],
    "playback.hashing": ["hash_json"],
    "playback.otlp": ["decode_otlp"],
    "playback.server.datasets": ["normalize_item"],
    "playback.server.monitors": ["DEFAULTS", "run_checks"],
    "playback.server.traces": ["is_http", "is_llm", "is_tool", "normalize_span", "summarize"],
    "playback.stats": ["mcnemar", "mean", "psi", "quantile", "wilson"],
    "playback.evals.client": ["ServerClient", "ServerError"],
}


class CloudSurface(unittest.TestCase):
    def test_every_name_importable(self):
        for module, names in CLOUD_SURFACE.items():
            m = importlib.import_module(module)
            for n in names:
                self.assertTrue(hasattr(m, n), f"{module}.{n} is used by the cloud app")


if __name__ == "__main__":
    unittest.main()
