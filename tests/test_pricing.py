"""Public pricing API: tables are built, never mutated globally; longest prefix wins; unknown models are flagged."""
from __future__ import annotations

import json
import os
import tempfile
import unittest

from playback import pricing


class PricingTest(unittest.TestCase):
    def test_overrides_and_file_build_a_new_table_without_touching_the_default(self):
        before = pricing.price_for("gpt-4o-2024-08-06")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "p.json")
            with open(path, "w") as f:
                json.dump({"my-model": [1, 2]}, f)
            t = pricing.load_prices(path, overrides={"gpt-4o": [9, 9]})
        self.assertEqual(pricing.price_for("my-model-v2", t), [1.0, 2.0])
        self.assertEqual(pricing.price_for("gpt-4o-2024-08-06", t), [9.0, 9.0])
        self.assertEqual(pricing.price_for("gpt-4o-2024-08-06"), before)
        self.assertIsNone(pricing.price_for("my-model-v2"))

    def test_longest_prefix_wins_and_unknown_is_flagged(self):
        t = {"gpt-4o": [1.0, 1.0], "gpt-4o-mini": [0.1, 0.1]}
        self.assertEqual(pricing.price_for("gpt-4o-mini-2024", t), [0.1, 0.1])
        self.assertEqual(pricing.cost_usd("gpt-4o", 1_000_000, 1_000_000, t), (2.0, True))
        self.assertEqual(pricing.cost_usd("nope", 5, 5, t), (0.0, False))
        self.assertEqual(pricing.cost_usd(None, 5, 5), (0.0, False))

    def test_bad_file_is_ignored(self):
        t = pricing.load_prices("/does/not/exist.json")
        self.assertEqual(t, pricing.load_prices(overrides={}))


if __name__ == "__main__":
    unittest.main()
