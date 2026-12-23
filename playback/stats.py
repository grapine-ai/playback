"""Measure experiment outcomes and monitor distribution drift."""
from __future__ import annotations

import math
from collections.abc import Sequence


def wilson(k: int, n: int, z: float = 1.96) -> dict:
    """Estimate a binomial rate and its Wilson confidence interval.

    Args:
        k: Number of observed successes.
        n: Number of trials.
        z: Normal quantile for the desired interval width.

    Returns:
        Rate, lower and upper bounds, and trial count.
    """
    if n == 0:
        return {"p": 0.0, "lo": 0.0, "hi": 0.0, "n": 0}
    p = k / n
    z2 = z * z
    denom = 1 + z2 / n
    centre = (p + z2 / (2 * n)) / denom
    half = (z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))) / denom
    return {"p": p, "lo": max(0.0, centre - half), "hi": min(1.0, centre + half), "n": n}


def _binom_cdf_half(k: int, n: int) -> float:
    """P(X <= k) for X ~ Binomial(n, 0.5), computed exactly."""
    return min(1.0, sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n)


def mcnemar(b: int, c: int) -> dict:
    """Compare paired binary outcomes without treating pairs as independent.

    Args:
        b: Pairs that regressed from pass to fail.
        c: Pairs that improved from fail to pass.

    Returns:
        P-value, method, and discordant-pair counts.

    The exact binomial test is used below 25 discordant pairs. A corrected
    chi-square approximation is used at or above that threshold.

    """
    n = b + c
    if n == 0:
        return {"b": b, "c": c, "p": 1.0, "method": "none"}
    if n < 25:
        return {"b": b, "c": c, "p": min(1.0, 2 * _binom_cdf_half(min(b, c), n)), "method": "exact"}
    chi2 = (abs(b - c) - 1) ** 2 / n
    return {"b": b, "c": c, "p": math.erfc(math.sqrt(chi2 / 2)), "method": "chi2"}


def quantile(sorted_values: Sequence[float], q: float) -> float:
    """Interpolate a quantile from values already sorted by the caller.

    Args:
        sorted_values: Ordered sample values.
        q: Quantile position between zero and one.

    Returns:
        Interpolated value, or NaN for an empty sample.
    """
    if not sorted_values:
        return math.nan
    pos = (len(sorted_values) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def psi(expected: Sequence[float], actual: Sequence[float], bins: int = 10) -> float:
    """Measure distribution shift using baseline-derived bin edges.

    Args:
        expected: Baseline sample used to define the bins.
        actual: Recent sample compared with the baseline.
        bins: Number of baseline quantile bins.

    Returns:
        PSI value, or NaN when either sample has fewer than five values.

    Bin edges are the baseline deciles. Rule of thumb: < 0.1 stable, 0.1-0.25 moderate shift, > 0.25 drift.
    """
    if len(expected) < 5 or len(actual) < 5:
        return math.nan
    s = sorted(expected)
    edges: list[float] = []
    for i in range(1, bins):
        e = quantile(s, i / bins)
        if not edges or e > edges[-1]:
            edges.append(e)

    def bucket(v: float) -> int:
        i = 0
        while i < len(edges) and v > edges[i]:
            i += 1
        return i

    def dist(xs: Sequence[float]) -> list[float]:
        counts = [0] * (len(edges) + 1)
        for x in xs:
            counts[bucket(x)] += 1
        return [max(c / len(xs), 1e-4) for c in counts]

    e, a = dist(expected), dist(actual)
    return sum((ai - ei) * math.log(ai / ei) for ei, ai in zip(e, a))


def mean(xs: Sequence[float]) -> float:
    """Return the arithmetic mean used in experiment summaries.

    Args:
        xs: Numeric observations to average.

    Returns:
        Arithmetic mean, or zero for an empty sequence.
    """
    return sum(xs) / len(xs) if xs else 0.0
