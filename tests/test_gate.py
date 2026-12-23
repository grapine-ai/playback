"""POST /api/experiments/{id}/gate (0.2.1): the CLI records its CI gate decision on the server (best effort)."""
from __future__ import annotations

import unittest

from playback.evals import ServerClient
from playback.evals.client import ServerError
from playback.server import start_server


class GateRecordTest(unittest.TestCase):
    def setUp(self):
        self.server = start_server(port=0, data_dir=None, monitor_interval=0, quiet=True)
        self.client = ServerClient(self.server.url)

    def tearDown(self):
        self.server.close()

    def test_gate_is_stored_on_the_experiment(self):
        item = {"itemId": "a", "itemHash": "h", "input": "x", "trials": [{"scores": {"ok": {"pass": True}}}]}
        exp = self.client.post("/api/experiments", {"name": "n", "label": "v2", "scorers": ["ok"], "items": [item]})
        r = self.client.post(f"/api/experiments/{exp['id']}/gate",
                             {"baseline": "exp_base", "passed": False, "fails": ["regression: ok 8 item(s) regressed"]})
        self.assertEqual(r["gate"]["passed"], False)
        stored = self.client.get(f"/api/experiments/{exp['id']}")
        self.assertEqual(stored["gate"]["baseline"], "exp_base")
        self.assertEqual(stored["gate"]["fails"], ["regression: ok 8 item(s) regressed"])

    def test_unknown_experiment_is_404(self):
        with self.assertRaises(ServerError) as cm:
            self.client.post("/api/experiments/exp_missing0/gate", {"passed": True})
        self.assertIn("404", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
