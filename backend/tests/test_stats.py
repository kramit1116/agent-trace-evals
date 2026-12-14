import random

import pytest
from scipy import stats

from ate.stats import bootstrap_mean, holm, mcnemar_exact_p, paired_gate, wilson


@pytest.mark.parametrize("k,n", [(0, 10), (10, 10), (7, 20), (95, 100), (1, 3)])
def test_wilson_matches_scipy(k, n):
    ci = stats.binomtest(k, n).proportion_ci(confidence_level=0.95, method="wilson")
    lo, hi = wilson(k, n)
    assert lo == pytest.approx(ci.low, abs=1e-4) and hi == pytest.approx(ci.high, abs=1e-4)


def test_bootstrap_interval_is_close_to_t_interval_and_repeatable():
    rng = random.Random(1)
    vals = [rng.random() for _ in range(300)]
    lo, hi = bootstrap_mean(vals, seed=5)
    t = stats.t.interval(0.95, len(vals) - 1, loc=sum(vals) / 300, scale=stats.sem(vals))
    assert lo == pytest.approx(t[0], abs=0.01) and hi == pytest.approx(t[1], abs=0.01)
    assert bootstrap_mean(vals, seed=5) == (lo, hi)


@pytest.mark.parametrize("b,c", [(0, 0), (3, 3), (10, 2), (1, 12), (25, 25)])
def test_mcnemar_matches_scipy_exact_binomial(b, c):
    expected = 1.0 if b + c == 0 else stats.binomtest(min(b, c), b + c, 0.5).pvalue
    assert mcnemar_exact_p(b, c) == pytest.approx(expected)


def test_holm_matches_known_values():
    assert holm([0.01, 0.04, 0.03]) == pytest.approx([0.03, 0.06, 0.06])
    assert holm([0.5]) == [0.5]


def _runs(n, base_rate, drop, seed):
    rng = random.Random(seed)
    base = [1.0 if rng.random() < base_rate else 0.0 for _ in range(n)]
    cand = [
        1.0 if (b and rng.random() > drop) or (not b and rng.random() < 0.02) else 0.0 for b in base
    ]
    return base, cand


def test_gate_fails_a_large_drop_and_passes_identical_runs():
    base, cand = _runs(400, 0.9, 0.25, 1)
    assert paired_gate(base, cand, margin=0.02).decision == "fail"
    assert paired_gate(base, base, margin=0.02).decision == "pass"


def test_gate_is_inconclusive_with_few_items():
    base, cand = _runs(15, 0.9, 0.1, 2)
    assert paired_gate(base, cand, margin=0.02).decision == "inconclusive"


def test_runs_must_match():
    with pytest.raises(ValueError):
        paired_gate([1.0], [1.0, 0.0], margin=0.01)


def test_false_alarm_rate_on_a_vs_a_is_at_most_alpha():
    """Re-run of the same version: each item has independent noise, true difference is zero."""
    alpha, trials, fails = 0.05, 300, 0
    for t in range(trials):
        rng = random.Random(1000 + t)
        truth = [rng.random() < 0.8 for _ in range(200)]
        a = [1.0 if (x if rng.random() > 0.1 else not x) else 0.0 for x in truth]
        b = [1.0 if (x if rng.random() > 0.1 else not x) else 0.0 for x in truth]
        fails += (
            paired_gate(a, b, margin=0.0, alpha=alpha, resamples=800, seed=t).decision == "fail"
        )
    rate = fails / trials
    # sampling error of a rate near 0.05 over 300 trials is about 0.013; allow 3 sigma
    assert rate <= alpha + 3 * (alpha * (1 - alpha) / trials) ** 0.5, rate
