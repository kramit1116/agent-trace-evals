"""Run evaluators over a dataset version's outputs and summarise each metric with an interval."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from . import stats
from .datasets import DatasetVersion
from .evaluators import Evaluator, Score


@dataclass
class MetricSummary:
    name: str
    version: str
    n: int
    mean: float
    ci: tuple[float, float]
    pass_rate: float | None
    pass_ci: tuple[float, float] | None


@dataclass
class RunResult:
    dataset: str  # name@version
    scores: dict[str, dict[str, Score]] = field(default_factory=dict)  # metric -> item id -> score
    versions: dict[str, str] = field(default_factory=dict)  # metric -> evaluator version
    missing: list[str] = field(default_factory=list)  # items without an output

    def summary(self, metric: str, seed: int = 0) -> MetricSummary:
        sc = list(self.scores[metric].values())
        vals = [s.value for s in sc]
        flags = [s.passed for s in sc if s.passed is not None]
        wins = sum(1 for f in flags if f)
        return MetricSummary(
            metric, self.versions[metric], len(vals), sum(vals) / len(vals) if vals else 0.0,
            stats.bootstrap_mean(vals, seed=seed),
            wins / len(flags) if flags else None,
            stats.wilson(wins, len(flags)) if flags else None,
        )  # fmt: skip


def run(
    dataset: DatasetVersion,
    outputs: Mapping[str, Any],
    evaluators: Sequence[Evaluator],
    traces: Callable[[str], Mapping[str, Any] | None] = lambda _id: None,
) -> RunResult:
    """Items with no output score 0 for every metric and are listed in `missing` (a crash is a failure)."""
    res = RunResult(dataset.ref())
    for ev in evaluators:
        res.versions[ev.name] = ev.version
        res.scores[ev.name] = {}
    for item in dataset.items:
        if item.id not in outputs:
            res.missing.append(item.id)
            for ev in evaluators:
                res.scores[ev.name][item.id] = Score(0.0, False, "no output")
            continue
        trace = traces(item.id)
        for ev in evaluators:
            res.scores[ev.name][item.id] = ev.score(item, outputs[item.id], trace)
    return res
