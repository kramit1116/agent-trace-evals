"""Confidence intervals and the paired tests behind the release gate. numpy-free on purpose."""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from math import comb


def wilson(successes: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    p = successes / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, centre - half), min(1.0, centre + half))


def _quantile(sorted_vals: list[float], q: float) -> float:
    pos = q * (len(sorted_vals) - 1)
    lo, hi = math.floor(pos), math.ceil(pos)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def bootstrap_mean(
    values: Sequence[float], *, resamples: int = 10_000, confidence: float = 0.95, seed: int = 0
) -> tuple[float, float]:
    """Two-sided percentile interval of the mean. The seed is stored with the result."""
    n = len(values)
    if n == 0:
        return (0.0, 0.0)
    rng = random.Random(seed)
    means = sorted(sum(values[rng.randrange(n)] for _ in range(n)) / n for _ in range(resamples))
    a = (1 - confidence) / 2
    return (_quantile(means, a), _quantile(means, 1 - a))


def mcnemar_exact_p(b: int, c: int) -> float:
    """Two-sided exact p-value on the discordant pairs (b: base-only passes, c: candidate-only)."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(comb(n, i) for i in range(k + 1)) / 2**n
    return float(min(1.0, 2 * tail))


def holm(pvalues: Sequence[float]) -> list[float]:
    """Holm-Bonferroni adjusted p-values, in the input order."""
    m = len(pvalues)
    order = sorted(range(m), key=lambda i: pvalues[i])
    adjusted = [0.0] * m
    running = 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (m - rank) * pvalues[i]))
        adjusted[i] = running
    return adjusted


@dataclass(frozen=True)
class GateResult:
    decision: str  # "pass", "fail" or "inconclusive"
    mean_diff: float
    lower: float  # one-sided lower bound of (candidate - baseline)
    upper: float  # one-sided upper bound
    items: int


def paired_gate(
    baseline: Sequence[float],
    candidate: Sequence[float],
    *,
    margin: float,
    alpha: float = 0.05,
    resamples: int = 5000,
    seed: int = 0,
    min_items: int = 30,
) -> GateResult:
    """Compare item by item.

    Fail when the upper bound of (candidate - baseline) is below -margin: the candidate is worse
    by more than the allowed amount. Pass when the lower bound is above -margin. Otherwise the data
    cannot tell, and the answer is "inconclusive". Below `min_items` it is always "inconclusive".
    """
    if len(baseline) != len(candidate):
        raise ValueError("runs must cover the same items")
    diffs = [c - b for b, c in zip(baseline, candidate, strict=True)]
    n = len(diffs)
    if n < max(2, min_items):  # a bootstrap on a handful of items is not trustworthy
        return GateResult("inconclusive", sum(diffs) / max(n, 1), -math.inf, math.inf, n)
    rng = random.Random(seed)
    means = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(resamples))
    lower, upper = _quantile(means, alpha), _quantile(means, 1 - alpha)
    mean = sum(diffs) / n
    if upper < -margin:
        decision = "fail"
    elif lower > -margin:
        decision = "pass"
    else:
        decision = "inconclusive"
    return GateResult(decision, mean, lower, upper, n)
