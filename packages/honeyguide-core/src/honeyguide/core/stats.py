"""Small statistics helpers shared by routing and evals.

A single passing run proves little about a non-deterministic system, so pass rates are
always reported with a confidence interval and regressions are declared by comparing
distributions, never single runs.
"""

from __future__ import annotations

import math
from statistics import NormalDist

__all__ = ["fisher_exact_less", "two_proportion_z", "wilson_interval"]


def wilson_interval(passes: int, runs: int, confidence: float = 0.95) -> tuple[float, float]:
    """Wilson score interval for a pass rate. Returns ``(0.0, 1.0)`` when there are no runs."""
    if runs <= 0:
        return (0.0, 1.0)
    if not 0 <= passes <= runs:
        raise ValueError("passes must be between 0 and runs")
    z = NormalDist().inv_cdf(0.5 + confidence / 2)
    p = passes / runs
    denom = 1 + z * z / runs
    centre = (p + z * z / (2 * runs)) / denom
    margin = (z / denom) * math.sqrt(p * (1 - p) / runs + z * z / (4 * runs * runs))
    low = 0.0 if passes == 0 else max(0.0, centre - margin)
    high = 1.0 if passes == runs else min(1.0, centre + margin)
    return (min(low, p), max(high, p))


def two_proportion_z(passes_a: int, runs_a: int, passes_b: int, runs_b: int) -> float:
    """One-sided p-value that B's pass rate is lower than A's (pooled two-proportion z-test)."""
    if runs_a <= 0 or runs_b <= 0:
        return 1.0
    p_a, p_b = passes_a / runs_a, passes_b / runs_b
    pooled = (passes_a + passes_b) / (runs_a + runs_b)
    se = math.sqrt(pooled * (1 - pooled) * (1 / runs_a + 1 / runs_b))
    if se == 0:
        return 1.0 if p_b >= p_a else 0.0
    z = (p_b - p_a) / se
    return NormalDist().cdf(z)


def _log_choose(n: int, k: int) -> float:
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def fisher_exact_less(passes_a: int, runs_a: int, passes_b: int, runs_b: int) -> float:
    """One-sided Fisher exact p-value that B passes less often than A.

    Exact for small samples, which is the normal case for eval suites that run each case
    five to twenty times.
    """
    if runs_a <= 0 or runs_b <= 0:
        return 1.0
    total_pass = passes_a + passes_b
    total = runs_a + runs_b
    denom = _log_choose(total, total_pass)
    low = max(0, total_pass - runs_a)
    p_value = 0.0
    for k in range(low, passes_b + 1):
        if total_pass - k > runs_a:
            continue
        p_value += math.exp(_log_choose(runs_b, k) + _log_choose(runs_a, total_pass - k) - denom)
    return min(1.0, p_value)
