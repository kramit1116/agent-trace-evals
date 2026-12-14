"""Release gate: compare a candidate run with a baseline, item by item, and fail only on evidence.

Rules (design section 8):
- both runs must be over the same dataset version and the same evaluator versions, or the gate refuses;
- each metric is judged on the per-item differences (candidate - baseline);
- a metric FAILS when its Holm-adjusted p-value for "worse by more than the margin" is below alpha;
- it PASSES when the lower bound of the difference is above -margin (Bonferroni-corrected);
- otherwise it is INCONCLUSIVE, which passes with a warning unless `strict` is set.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from math import comb
from typing import Any

from . import stats


class GateRefused(Exception):
    pass


@dataclass
class MetricVerdict:
    metric: str
    decision: str  # pass | fail | inconclusive
    n: int
    baseline_mean: float
    candidate_mean: float
    mean_diff: float
    lower: float
    upper: float
    p_worse: float
    p_adjusted: float = 1.0
    test: str = "paired bootstrap"
    worse_items: int = 0
    note: str = ""


def _binary(xs: Sequence[float]) -> bool:
    return all(x in (0.0, 1.0) for x in xs)


def _p_worse(
    diffs: list[float],
    b: Sequence[float],
    c: Sequence[float],
    margin: float,
    resamples: int,
    seed: int,
) -> tuple[float, str]:
    """One-sided p-value for H0: the candidate is worse by at least `margin` (or no better)."""
    if margin == 0 and _binary(b) and _binary(c):
        wins_b = sum(
            1 for x, y in zip(b, c, strict=True) if x == 1 and y == 0
        )  # baseline-only passes
        wins_c = sum(1 for x, y in zip(b, c, strict=True) if x == 0 and y == 1)
        n = wins_b + wins_c
        # one-sided exact: P(candidate-only <= wins_c | n discordant pairs, p=1/2)
        p = sum(comb(n, i) for i in range(wins_c + 1)) / 2**n if n else 1.0
        return p, "exact McNemar (one-sided)"
    n = len(diffs)
    rng = random.Random(seed)
    # shift the differences so that the null (true mean = -margin) holds, then resample
    mean = sum(diffs) / n
    shifted = [d - mean - margin for d in diffs]
    obs = mean
    hits = 0
    for _ in range(resamples):
        m = sum(shifted[rng.randrange(n)] for _ in range(n)) / n
        if m <= obs:
            hits += 1
    return (hits + 1) / (resamples + 1), "shifted paired bootstrap"


def compare(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    metrics: Sequence[str] | None = None,
    margin: float = 0.02,
    alpha: float = 0.05,
    min_items: int = 30,
    strict: bool = False,
    resamples: int = 5000,
    seed: int = 0,
) -> dict[str, Any]:
    """Runs are {"dataset": "name@ver", "versions": {metric: ver}, "scores": {metric: {item: value}}}."""
    if baseline["dataset"] != candidate["dataset"]:
        raise GateRefused(
            f"different dataset versions: {baseline['dataset']} vs {candidate['dataset']}"
        )
    names = list(metrics) if metrics else sorted(set(baseline["scores"]) & set(candidate["scores"]))
    if not names:
        raise GateRefused("no metric in common")
    for m in names:
        if m not in baseline["scores"] or m not in candidate["scores"]:
            raise GateRefused(f"metric {m!r} is missing from one run")
        if baseline["versions"][m] != candidate["versions"][m]:
            raise GateRefused(
                f"evaluator {m!r} changed version: {baseline['versions'][m]} vs {candidate['versions'][m]}"
            )
        if set(baseline["scores"][m]) != set(candidate["scores"][m]):
            raise GateRefused(f"runs do not score the same items for {m!r}")
    verdicts: list[MetricVerdict] = []
    k = len(names)
    for m in names:
        ids = sorted(baseline["scores"][m])
        b = [float(baseline["scores"][m][i]) for i in ids]
        c = [float(candidate["scores"][m][i]) for i in ids]
        diffs = [y - x for x, y in zip(b, c, strict=True)]
        n = len(diffs)
        if n < max(2, min_items):
            verdicts.append(MetricVerdict(m, "inconclusive", n, sum(b) / max(n, 1), sum(c) / max(n, 1),
                                          sum(diffs) / max(n, 1), float("-inf"), float("inf"), 1.0, 1.0,
                                          note=f"only {n} items; at least {min_items} are needed"))  # fmt: skip
            continue
        g = stats.paired_gate(
            b,
            c,
            margin=margin,
            alpha=alpha / k,
            resamples=resamples,
            seed=seed,
            min_items=min_items,
        )
        p, test = _p_worse(diffs, b, c, margin, resamples, seed)
        verdicts.append(MetricVerdict(m, g.decision, n, sum(b) / n, sum(c) / n, g.mean_diff, g.lower, g.upper,
                                      p, test=test, worse_items=sum(1 for d in diffs if d < 0)))  # fmt: skip
    adj = stats.holm([v.p_worse for v in verdicts])
    for v, a in zip(verdicts, adj, strict=True):
        v.p_adjusted = a
        if v.note:
            continue
        if a < alpha and v.mean_diff < -margin:
            v.decision = "fail"
        elif v.decision == "fail":  # the interval alone said worse, but Holm does not support it
            v.decision = "inconclusive"
    failed = [v for v in verdicts if v.decision == "fail"]
    unsure = [v for v in verdicts if v.decision == "inconclusive"]
    decision = "fail" if failed else ("fail" if unsure and strict else "pass")
    return {
        "decision": decision,
        "dataset": baseline["dataset"],
        "margin": margin,
        "alpha": alpha,
        "warnings": [
            f"{v.metric}: inconclusive" + (f" ({v.note})" if v.note else "") for v in unsure
        ],
        "metrics": [asdict(v) for v in verdicts],
    }


def render(report: Mapping[str, Any]) -> str:
    lines = [
        f"gate {report['decision'].upper()}  dataset {report['dataset']}  margin {report['margin']}  alpha {report['alpha']}",
        "",
    ]
    lines.append(f"{'metric':<20}{'verdict':<14}{'n':>5}{'base':>8}{'cand':>8}{'diff':>9}  {'interval':<18}{'p adj':>8}  test")  # fmt: skip
    for m in report["metrics"]:
        lo = "-inf" if m["lower"] == float("-inf") else f"{m['lower']:+.3f}"
        hi = "+inf" if m["upper"] == float("inf") else f"{m['upper']:+.3f}"
        lines.append(f"{m['metric']:<20}{m['decision']:<14}{m['n']:>5}{m['baseline_mean']:>8.3f}{m['candidate_mean']:>8.3f}"
                     f"{m['mean_diff']:>+9.3f}  [{lo}, {hi}]".ljust(88) + f"{m['p_adjusted']:>8.4f}  {m['test']}")  # fmt: skip
    lines += [""] + [f"warning: {w}" for w in report["warnings"]]
    return "\n".join(lines)
