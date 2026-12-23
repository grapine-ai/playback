import math
import unittest

from playback.compare import compare_experiments, summarize_experiment
from playback.stats import mcnemar, psi, quantile, wilson


class StatsTest(unittest.TestCase):
    def test_wilson_known_value(self):
        w = wilson(8, 10)
        self.assertAlmostEqual(w["lo"], 0.490, places=3)
        self.assertAlmostEqual(w["hi"], 0.943, places=3)
        self.assertEqual(wilson(0, 0)["p"], 0)

    def test_mcnemar_exact(self):
        self.assertAlmostEqual(mcnemar(8, 0)["p"], 2 * 0.5 ** 8)   # 0.0078
        self.assertAlmostEqual(mcnemar(6, 0)["p"], 0.03125)
        self.assertAlmostEqual(mcnemar(3, 3)["p"], 1.0)
        self.assertEqual(mcnemar(0, 0)["method"], "none")

    def test_mcnemar_chi2_for_large_counts(self):
        r = mcnemar(30, 10)
        self.assertEqual(r["method"], "chi2")
        chi2 = (abs(30 - 10) - 1) ** 2 / 40
        self.assertAlmostEqual(r["p"], math.erfc(math.sqrt(chi2 / 2)))
        self.assertLess(r["p"], 0.01)

    def test_quantile(self):
        self.assertEqual(quantile([1, 2, 3, 4], 0.5), 2.5)
        self.assertTrue(math.isnan(quantile([], 0.5)))

    def test_psi(self):
        base = [float(i) for i in range(100)]
        self.assertLess(psi(base, base), 0.01)
        self.assertGreater(psi(base, [x + 80 for x in base[:30]]), 0.25)
        self.assertTrue(math.isnan(psi([1, 2], [1, 2])))

    def test_compare_pairs_by_hash_and_skips_not_applicable(self):
        def exp(eid, results, hashes=None):
            items = [{"itemId": f"i{n}", "itemHash": (hashes or {}).get(n, "h"),
                      "trials": [{"scores": {} if r is None else {"s": {"pass": r}}}]} for n, r in enumerate(results)]
            return {"id": eid, "items": items, "summary": summarize_experiment(items, ["s"])}
        a = exp("a", [True] * 8 + [None])
        b = exp("b", [False] * 8 + [None])
        c = compare_experiments(a, b)
        self.assertEqual(c["scorers"]["s"]["regressions"], 8)
        self.assertEqual(c["scorers"]["s"]["verdict"], "regression")
        edited = exp("e", [False] * 8 + [None], hashes={n: "other" for n in range(8)})
        c2 = compare_experiments(a, edited)
        self.assertEqual(c2["pairedItems"], 1)
        self.assertEqual(len(c2["excluded"]), 8)
        self.assertEqual(c2["scorers"]["s"]["verdict"], "no significant change")


if __name__ == "__main__":
    unittest.main()
