"""Spec 27 verdict tests: paired delta intervals, verdict states, headlines and item sets."""
from __future__ import annotations

import math
import unittest


def _scorer(*, both_pass=0, both_fail=0, regressions=0, improvements=0,
            regressed_items=(), improved_items=(), verdict="no significant change",
            p=1.0, baseline_rate=0.5, candidate_rate=0.5):
    return {
        "baselineRate": baseline_rate,
        "candidateRate": candidate_rate,
        "delta": candidate_rate - baseline_rate,
        "pairs": both_pass + both_fail + regressions + improvements,
        "bothPass": both_pass,
        "bothFail": both_fail,
        "regressions": regressions,
        "improvements": improvements,
        "regressedItems": list(regressed_items),
        "improvedItems": list(improved_items),
        "p": p,
        "method": "exact",
        "verdict": verdict,
    }


class _VerdictCase(unittest.TestCase):
    def verdict_module(self):
        try:
            import playback.server.verdict as mod
        except ImportError as exc:
            self.fail(f"playback.server.verdict is missing: {exc}")
        for name in ("paired_delta", "build_verdict"):
            if not hasattr(mod, name):
                self.fail(f"playback.server.verdict.{name} is missing")
        return mod

    def comparison(self, paired_items, scorers):
        return {"pairedItems": paired_items, "scorers": scorers}


class PairedDeltaTests(_VerdictCase):
    def test_non_positive_n_returns_zero_delta(self):
        pd = self.verdict_module().paired_delta
        for n in (0, -1, -25):
            with self.subTest(n=n):
                self.assertEqual(pd(3, 2, n), {"points": 0.0, "lo": 0.0, "hi": 0.0})

    def test_zero_counts_with_positive_n_returns_zero_interval(self):
        pd = self.verdict_module().paired_delta
        self.assertEqual(pd(0, 0, 10), {"points": 0.0, "lo": 0.0, "hi": 0.0})

    def test_hero_case_points_and_interval(self):
        pd = self.verdict_module().paired_delta
        delta = pd(8, 0, 24)
        self.assertEqual(set(delta), {"points", "lo", "hi"})
        self.assertAlmostEqual(delta["points"], -33.3333333333, places=6)
        self.assertAlmostEqual(delta["lo"], -52.1934421269, places=6)
        self.assertAlmostEqual(delta["hi"], -14.4732245398, places=6)
        self.assertLess(delta["lo"], delta["points"])
        self.assertLess(delta["points"], delta["hi"])

    def test_symmetry_and_known_formula_values(self):
        pd = self.verdict_module().paired_delta
        down = pd(3, 0, 10)
        up = pd(0, 3, 10)
        self.assertAlmostEqual(down["points"], -30.0, places=9)
        self.assertAlmostEqual(down["lo"], -58.4030984225, places=6)
        self.assertAlmostEqual(down["hi"], -1.5969015775, places=6)
        self.assertAlmostEqual(up["points"], 30.0, places=9)
        self.assertAlmostEqual(up["lo"], -down["hi"], places=9)
        self.assertAlmostEqual(up["hi"], -down["lo"], places=9)

    def test_interval_clamps_to_minus_and_plus_one_hundred_points(self):
        pd = self.verdict_module().paired_delta
        high = pd(0, 9, 10)
        low = pd(9, 0, 10)
        self.assertAlmostEqual(high["points"], 90.0, places=9)
        self.assertAlmostEqual(high["lo"], 71.4058073582, places=6)
        self.assertEqual(high["hi"], 100.0)
        self.assertAlmostEqual(low["points"], -90.0, places=9)
        self.assertEqual(low["lo"], -100.0)
        self.assertAlmostEqual(low["hi"], -71.4058073582, places=6)

    def test_small_counts_and_zero_variance_cases(self):
        pd = self.verdict_module().paired_delta
        self.assertEqual(pd(1, 0, 1), {"points": -100.0, "lo": -100.0, "hi": -100.0})
        single_mixed = pd(1, 0, 2)
        self.assertAlmostEqual(single_mixed["points"], -50.0, places=9)
        self.assertEqual(single_mixed["lo"], -100.0)
        self.assertAlmostEqual(single_mixed["hi"], 19.2964645563, places=6)
        balanced = pd(1, 1, 2)
        self.assertAlmostEqual(balanced["points"], 0.0, places=9)
        self.assertEqual(balanced["lo"], -100.0)
        self.assertEqual(balanced["hi"], 100.0)

    def test_interval_always_bounds_points_within_limits(self):
        pd = self.verdict_module().paired_delta
        for regressions, improvements, n in (
            (8, 0, 24), (0, 8, 24), (5, 2, 30), (2, 5, 30), (9, 0, 10),
            (0, 9, 10), (1, 0, 2), (0, 0, 12), (4, 4, 40),
        ):
            with self.subTest(regressions=regressions, improvements=improvements, n=n):
                delta = pd(regressions, improvements, n)
                self.assertGreaterEqual(delta["lo"], -100.0)
                self.assertLessEqual(delta["hi"], 100.0)
                self.assertLessEqual(delta["lo"], delta["points"])
                self.assertLessEqual(delta["points"], delta["hi"])
                self.assertTrue(all(math.isfinite(delta[k]) for k in ("points", "lo", "hi")))


class BuildVerdictTests(_VerdictCase):
    def test_hero_regression_exact_state_headline_and_row(self):
        mod = self.verdict_module()
        regressed_ids = ["i23", "i03", "i17", "i00", "i11", "i05", "i08", "i14"]
        comparison = self.comparison(24, {
            "correct": _scorer(
                both_pass=16, both_fail=0, regressions=8, improvements=0,
                regressed_items=regressed_ids, improved_items=[], verdict="regression",
                p=0.0078125, baseline_rate=1.0, candidate_rate=16 / 24,
            ),
        })
        result = mod.build_verdict(comparison)
        self.assertEqual(set(result), {"state", "headline", "regressedItems", "improvedItems", "scorers"})
        self.assertEqual(result["state"], "regression")
        self.assertEqual(result["headline"], "Don't ship: 8 of 24 cases got worse (p = 0.0078)")
        self.assertEqual(result["regressedItems"], sorted(regressed_ids))
        self.assertEqual(result["improvedItems"], [])
        self.assertEqual(len(result["scorers"]), 1)
        row = result["scorers"][0]
        self.assertEqual(
            set(row),
            {"scorer", "verdict", "p", "n", "baselineRate", "candidateRate",
             "regressions", "improvements", "delta"},
        )
        self.assertEqual(row["scorer"], "correct")
        self.assertEqual(row["verdict"], "regression")
        self.assertEqual(row["p"], 0.0078125)
        self.assertEqual(row["n"], 24)
        self.assertEqual(row["baselineRate"], 1.0)
        self.assertEqual(row["candidateRate"], 16 / 24)
        self.assertEqual(row["regressions"], 8)
        self.assertEqual(row["improvements"], 0)
        self.assertAlmostEqual(row["delta"]["points"], -33.3333333333, places=6)
        self.assertAlmostEqual(row["delta"]["lo"], -52.1934421269, places=6)
        self.assertAlmostEqual(row["delta"]["hi"], -14.4732245398, places=6)

    def test_caution_uses_smallest_p_among_scorers_with_regressions(self):
        mod = self.verdict_module()
        comparison = self.comparison(20, {
            "A": _scorer(both_pass=14, regressions=2, regressed_items=["x", "y"],
                         verdict="no significant change", p=0.5),
            "B": _scorer(both_pass=12, regressions=3, regressed_items=["z"],
                         verdict="no significant change", p=0.25),
            "C": _scorer(both_pass=10, improvements=5, improved_items=["w"],
                         verdict="improvement", p=0.001),
        })
        result = mod.build_verdict(comparison)
        self.assertEqual(result["state"], "caution")
        self.assertEqual(result["headline"], "Careful: 3 cases got worse, but not enough to be sure (p = 0.2500)")
        self.assertEqual(result["regressedItems"], ["x", "y", "z"])
        self.assertEqual(result["improvedItems"], ["w"])

    def test_safe_with_improvements_counts_distinct_improved_items(self):
        mod = self.verdict_module()
        comparison = self.comparison(10, {
            "A": _scorer(both_pass=8, improvements=1, improved_items=["i2", "i1"],
                         verdict="improvement", p=0.02),
            "B": _scorer(both_pass=6, improvements=2, improved_items=["i2", "i3"],
                         verdict="no significant change", p=0.3),
        })
        result = mod.build_verdict(comparison)
        self.assertEqual(result["state"], "safe")
        self.assertEqual(result["headline"], "Safe to ship: no case got worse, 3 improved")
        self.assertEqual(result["regressedItems"], [])
        self.assertEqual(result["improvedItems"], ["i1", "i2", "i3"])

    def test_safe_without_improvements_reports_paired_count(self):
        mod = self.verdict_module()
        comparison = self.comparison(12, {
            "correct": _scorer(both_pass=12, both_fail=0, regressions=0, improvements=0,
                               verdict="no significant change", p=1.0,
                               baseline_rate=1.0, candidate_rate=1.0),
        })
        result = mod.build_verdict(comparison)
        self.assertEqual(result["state"], "safe")
        self.assertEqual(result["headline"], "Safe to ship: no case got worse across 12 cases")
        self.assertEqual(result["regressedItems"], [])
        self.assertEqual(result["improvedItems"], [])
        row = result["scorers"][0]
        self.assertEqual(row["n"], 12)
        self.assertEqual(row["delta"], {"points": 0.0, "lo": 0.0, "hi": 0.0})

    def test_regression_multiple_scorers_smallest_p_and_distinct_items(self):
        mod = self.verdict_module()
        comparison = self.comparison(30, {
            "A": _scorer(both_pass=10, both_fail=2, regressions=2, improvements=0,
                         regressed_items=["a", "b"], verdict="regression", p=0.04,
                         baseline_rate=0.8, candidate_rate=0.6),
            "B": _scorer(both_pass=8, both_fail=1, regressions=2, improvements=1,
                         regressed_items=["a", "c"], improved_items=["a"],
                         verdict="regression", p=0.0078, baseline_rate=0.9, candidate_rate=0.8),
            "C": _scorer(both_pass=12, both_fail=0, regressions=0, improvements=3,
                         improved_items=["d"], verdict="improvement", p=0.0001,
                         baseline_rate=0.7, candidate_rate=0.9),
        })
        result = mod.build_verdict(comparison)
        self.assertEqual(result["state"], "regression")
        self.assertEqual(result["headline"], "Don't ship: 3 of 30 cases got worse (p = 0.0078)")
        self.assertEqual(result["regressedItems"], ["a", "b", "c"])
        self.assertEqual(result["improvedItems"], ["d"])
        self.assertEqual([r["scorer"] for r in result["scorers"]], ["A", "B", "C"])
        self.assertEqual([r["n"] for r in result["scorers"]], [14, 12, 15])
        self.assertEqual([r["p"] for r in result["scorers"]], [0.04, 0.0078, 0.0001])
        self.assertEqual(result["scorers"][0]["regressions"], 2)
        self.assertEqual(result["scorers"][1]["improvements"], 1)

    def test_insufficient_for_no_paired_items_or_no_scorers(self):
        mod = self.verdict_module()
        headline = "Nothing to compare: no items are shared by both experiments"
        cases = [
            (self.comparison(0, {}), 0),
            (self.comparison(5, {}), 0),
            (self.comparison(0, {
                "s": _scorer(regressions=1, regressed_items=["x"], verdict="regression", p=0.01),
            }), 1),
        ]
        for comparison, row_count in cases:
            with self.subTest(paired=comparison["pairedItems"], scorers=list(comparison["scorers"])):
                result = mod.build_verdict(comparison)
                self.assertEqual(result["state"], "insufficient")
                self.assertEqual(result["headline"], headline)
                self.assertEqual(len(result["scorers"]), row_count)
                self.assertEqual(result["improvedItems"], [])

    def test_p_value_formatting_four_decimals_and_below_threshold(self):
        mod = self.verdict_module()

        def regression_headline(p):
            comparison = self.comparison(24, {
                "s": _scorer(both_pass=16, regressions=1, regressed_items=["x"],
                             verdict="regression", p=p),
            })
            return mod.build_verdict(comparison)["headline"]

        self.assertEqual(regression_headline(0.0078125),
                         "Don't ship: 1 of 24 cases got worse (p = 0.0078)")
        self.assertEqual(regression_headline(0.123456),
                         "Don't ship: 1 of 24 cases got worse (p = 0.1235)")
        self.assertEqual(regression_headline(0.5),
                         "Don't ship: 1 of 24 cases got worse (p = 0.5000)")
        self.assertEqual(regression_headline(0.0001),
                         "Don't ship: 1 of 24 cases got worse (p = 0.0001)")
        self.assertEqual(regression_headline(0.0000999),
                         "Don't ship: 1 of 24 cases got worse (p = < 0.0001)")

        caution = self.comparison(10, {
            "s": _scorer(both_pass=8, regressions=1, regressed_items=["x"],
                         verdict="no significant change", p=0.0000999),
        })
        self.assertEqual(
            mod.build_verdict(caution)["headline"],
            "Careful: 1 cases got worse, but not enough to be sure (p = < 0.0001)",
        )

    def test_row_delta_uses_paired_delta_and_ignores_extra_scorer_fields(self):
        mod = self.verdict_module()
        comparison = self.comparison(24, {
            "correct": _scorer(both_pass=14, both_fail=2, regressions=3, improvements=5,
                               regressed_items=["r1", "r2"], improved_items=["i1", "i2", "i3"],
                               verdict="no significant change", p=0.2,
                               baseline_rate=0.9, candidate_rate=0.75),
        })
        result = mod.build_verdict(comparison)
        row = result["scorers"][0]
        self.assertEqual(row["n"], 24)
        self.assertNotIn("method", row)
        self.assertEqual(row["delta"], mod.paired_delta(3, 5, 24))
        self.assertEqual(result["state"], "caution")


if __name__ == "__main__":
    unittest.main()
