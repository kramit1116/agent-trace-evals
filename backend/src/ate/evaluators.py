"""Checks behind one interface. A score is a value in [0, 1]; a code check is deterministic."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class Item:
    id: str
    input: Any
    reference: Any = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Score:
    value: float
    passed: bool | None = None
    explanation: str = ""
    cost_usd: float = 0.0
    latency_ms: float = 0.0


class Evaluator(Protocol):
    name: str
    version: str  # changes whenever the logic or the prompt changes
    kind: str  # "code" or "judge"

    def score(self, item: Item, output: Any, trace: Mapping[str, Any] | None = None) -> Score: ...


def _ok(passed: bool, why: str = "") -> Score:
    return Score(1.0 if passed else 0.0, passed, why)


class ExactMatch:
    kind = "code"

    def __init__(self, name: str = "exact_match", normalise: bool = True):
        self.name, self.version, self.normalise = name, "1", normalise

    def score(self, item: Item, output: Any, trace: Mapping[str, Any] | None = None) -> Score:
        def n(v: Any) -> Any:
            return " ".join(v.split()).lower() if self.normalise and isinstance(v, str) else v

        return _ok(n(output) == n(item.reference))


class JsonValid:
    """Output parses as JSON and has every required key (a light schema check, no extra dependency)."""

    kind = "code"

    def __init__(self, required: tuple[str, ...] = (), name: str = "json_valid"):
        self.name, self.version, self.required = name, "1", required

    def score(self, item: Item, output: Any, trace: Mapping[str, Any] | None = None) -> Score:
        try:
            data = json.loads(output) if isinstance(output, str) else output
        except json.JSONDecodeError as e:
            return _ok(False, f"not JSON: {e.msg}")
        if not isinstance(data, dict):
            return _ok(False, "not an object")
        missing = [k for k in self.required if k not in data]
        return _ok(not missing, f"missing {missing}" if missing else "")


def _same(a: Any, b: Any, tol: float) -> bool:
    if isinstance(a, int | float) and isinstance(b, int | float) and not isinstance(a, bool):
        return abs(a - b) <= tol
    if isinstance(a, str) and isinstance(b, str):
        return " ".join(a.split()).lower() == " ".join(b.split()).lower()
    return bool(a == b)


class FieldF1:
    """Field-level F1 of an extracted object against the reference (invoice extraction).

    A field counts as correct when the key exists in both and the values match (numbers within `tol`).
    Precision = correct / fields the output gave; recall = correct / fields the reference has.
    """

    kind = "code"

    def __init__(self, tol: float = 0.01, name: str = "field_f1"):
        self.name, self.version, self.tol = name, "1", tol

    def score(self, item: Item, output: Any, trace: Mapping[str, Any] | None = None) -> Score:
        try:
            out = json.loads(output) if isinstance(output, str) else output
        except json.JSONDecodeError:
            return Score(0.0, False, "output is not JSON")
        ref = item.reference or {}
        if not isinstance(out, dict) or not isinstance(ref, dict):
            return Score(0.0, False, "expected objects")
        correct = sum(1 for k, v in ref.items() if k in out and _same(out[k], v, self.tol))
        p = correct / len(out) if out else 0.0
        r = correct / len(ref) if ref else 1.0
        f1 = 0.0 if p + r == 0 else 2 * p * r / (p + r)
        wrong = sorted(k for k in ref if k not in out or not _same(out[k], ref[k], self.tol))
        return Score(f1, f1 == 1.0, f"wrong or missing: {wrong}" if wrong else "")


class Regex:
    kind = "code"

    def __init__(self, pattern: str, name: str = "regex", must_match: bool = True):
        self.name, self.version, self.must = name, "1", must_match
        self.rx = re.compile(pattern)

    def score(self, item: Item, output: Any, trace: Mapping[str, Any] | None = None) -> Score:
        return _ok(bool(self.rx.search(str(output))) == self.must)


class ToolSequence:
    """The names of the tool spans, in start order, must equal the expected list (or contain it in order)."""

    kind = "code"

    def __init__(self, expected: list[str], strict: bool = True, name: str = "tool_sequence"):
        self.name, self.version, self.expected, self.strict = name, "1", expected, strict

    def score(self, item: Item, output: Any, trace: Mapping[str, Any] | None = None) -> Score:
        if trace is None:
            return Score(0.0, False, "no trace linked to this item")
        spans: list[Mapping[str, Any]] = []

        def walk(nodes: list[Mapping[str, Any]]) -> None:
            for s in nodes:
                spans.append(s)
                walk(s.get("children", []))

        walk(trace["roots"])
        calls = [
            s["tool_name"] for s in sorted(spans, key=lambda s: s["start_ns"]) if s.get("tool_name")
        ]
        if self.strict:
            return _ok(calls == self.expected, f"called {calls}")
        it = iter(calls)
        return _ok(all(t in it for t in self.expected), f"called {calls}")


class Budget:
    """Fails when a trace used more than `max_tokens`, cost or time. Unknown cost passes with a note."""

    kind = "code"

    def __init__(
        self, max_tokens: int | None = None, max_usd: float | None = None,
        max_seconds: float | None = None, name: str = "budget",
    ):  # fmt: skip
        self.name, self.version = name, "1"
        self.max_tokens, self.max_usd, self.max_seconds = max_tokens, max_usd, max_seconds

    def score(self, item: Item, output: Any, trace: Mapping[str, Any] | None = None) -> Score:
        if trace is None:
            return Score(0.0, False, "no trace linked to this item")
        why = []
        tokens = trace["input_tokens"] + trace["output_tokens"]
        if self.max_tokens is not None and tokens > self.max_tokens:
            why.append(f"{tokens} tokens > {self.max_tokens}")
        if (
            self.max_usd is not None
            and trace["cost_usd"] is not None
            and trace["cost_usd"] > self.max_usd
        ):
            why.append(f"${trace['cost_usd']:.4f} > ${self.max_usd}")
        if self.max_seconds is not None and trace["duration_ns"] / 1e9 > self.max_seconds:
            why.append(f"{trace['duration_ns'] / 1e9:.1f}s > {self.max_seconds}s")
        return _ok(not why, "; ".join(why))


Factory = Callable[..., Evaluator]
REGISTRY: dict[str, Factory] = {
    "exact_match": ExactMatch,
    "json_valid": JsonValid,
    "field_f1": FieldF1,
    "regex": Regex,
    "tool_sequence": ToolSequence,
    "budget": Budget,
}


def build(kind: str, **params: Any) -> Evaluator:
    if kind not in REGISTRY:
        raise KeyError(f"unknown evaluator {kind!r}; known: {sorted(REGISTRY)}")
    return REGISTRY[kind](**params)
