"""Model-judged checks behind the same Evaluator interface, plus agreement with human labels.

Providers: `RecordedProvider` replays stored answers by request hash (tests and CI need no model),
`OpenAICompatible` calls any chat-completions server (llama.cpp, vLLM, a hosted API) and can write a
recording. A judge answer must be JSON {"pass": bool, "reason": str}; anything else is an error score,
never a silent pass.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from . import stats
from .evaluators import Item, Score


class JudgeError(Exception):
    """The judge answered, but not in the agreed form. It is not a verdict, so it is not scored 0."""


class Provider(Protocol):
    def complete(self, prompt: str) -> str: ...


def request_hash(model: str, prompt: str) -> str:
    return hashlib.sha256(f"{model}\n{prompt}".encode()).hexdigest()


class RecordedProvider:
    """Replays answers from a JSON file {hash: answer}. An unknown request raises: never guess."""

    def __init__(self, path: str | Path, model: str = "recorded"):
        self.model = model
        self.answers: dict[str, str] = json.loads(Path(path).read_text())

    def complete(self, prompt: str) -> str:
        h = request_hash(self.model, prompt)
        if h not in self.answers:
            raise KeyError(f"no recorded answer for request {h[:12]}")
        return self.answers[h]


class OpenAICompatible:
    def __init__(
        self, base_url: str, model: str, api_key: str = "", record_to: str | Path | None = None
    ):
        self.base_url, self.model, self.api_key = base_url.rstrip("/"), model, api_key
        self.record_to = Path(record_to) if record_to else None

    def complete(self, prompt: str) -> str:
        import httpx

        headers = {"authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        r = httpx.post(
            f"{self.base_url}/chat/completions", headers=headers, timeout=120,
            json={"model": self.model, "temperature": 0, "messages": [{"role": "user", "content": prompt}]},
        )  # fmt: skip
        r.raise_for_status()
        text: str = r.json()["choices"][0]["message"]["content"]
        if self.record_to:
            data = json.loads(self.record_to.read_text()) if self.record_to.exists() else {}
            data[request_hash(self.model, prompt)] = text
            self.record_to.write_text(json.dumps(data, indent=1, sort_keys=True))
        return text


class SpendLimit(Exception):
    pass


class AnthropicProvider:
    """Anthropic Messages API through httpx, with a hard spend stop and an optional recording.

    Prices are per million tokens and are passed in (check the current price list before a run).
    The key is read from the environment by the caller and sent only to `base_url`.
    """

    def __init__(
        self, api_key: str, model: str, *, max_usd: float, usd_per_mtok: tuple[float, float],
        record_to: str | Path | None = None, base_url: str = "https://api.anthropic.com",
    ):  # fmt: skip
        self.api_key, self.model, self.max_usd = api_key, model, max_usd
        self.price_in, self.price_out = usd_per_mtok
        self.record_to = Path(record_to) if record_to else None
        self.base_url = base_url.rstrip("/")
        self.input_tokens = self.output_tokens = self.calls = 0

    @property
    def spent_usd(self) -> float:
        return (self.input_tokens * self.price_in + self.output_tokens * self.price_out) / 1e6

    def complete(self, prompt: str) -> str:
        import httpx

        if self.spent_usd >= self.max_usd:
            raise SpendLimit(f"spent {self.spent_usd:.4f} USD of {self.max_usd} USD")
        r = httpx.post(
            f"{self.base_url}/v1/messages",
            headers={"x-api-key": self.api_key, "anthropic-version": "2023-06-01"},
            timeout=120,
            json={"model": self.model, "max_tokens": 200,
                  "messages": [{"role": "user", "content": prompt}]},
        )  # fmt: skip
        if r.status_code >= 400:  # the body names the problem; it never holds our key
            raise RuntimeError(f"Anthropic API answered {r.status_code}: {r.text[:300]}")
        body = r.json()
        self.calls += 1
        self.input_tokens += int(body["usage"]["input_tokens"])
        self.output_tokens += int(body["usage"]["output_tokens"])
        text: str = "".join(b.get("text", "") for b in body["content"] if b.get("type") == "text")
        if self.record_to:
            data = json.loads(self.record_to.read_text()) if self.record_to.exists() else {}
            data[request_hash(self.model, prompt)] = text
            self.record_to.write_text(json.dumps(data, indent=1, sort_keys=True))
        return text


PROMPT = """You are checking an AI system's answer against a rubric.
Rubric: {rubric}
Input: {input}
Reference (may be empty): {reference}
Answer to check: {output}
Reply with JSON only: {{"pass": true or false, "reason": "one sentence"}}"""


class Judge:
    kind = "judge"

    def __init__(self, name: str, rubric: str, provider: Provider, version: str = "1"):
        self.name, self.rubric, self.provider = name, rubric, provider
        # the version covers the rubric text, so editing the rubric cannot keep the same version
        self.version = f"{version}-{hashlib.sha256((rubric + PROMPT).encode()).hexdigest()[:8]}"
        self._cache: dict[str, Score] = {}

    def score(self, item: Item, output: Any, trace: Mapping[str, Any] | None = None) -> Score:
        prompt = PROMPT.format(
            rubric=self.rubric, input=json.dumps(item.input, ensure_ascii=False),
            reference=json.dumps(item.reference, ensure_ascii=False), output=json.dumps(output, ensure_ascii=False),
        )  # fmt: skip
        if (
            prompt in self._cache
        ):  # cached by (evaluator version, item, output): the prompt holds all three
            return self._cache[prompt]
        t = time.monotonic()
        raw = self.provider.complete(prompt)  # provider failures propagate: they are not a verdict
        try:
            answer = json.loads(raw)
            passed = answer["pass"]
            if not isinstance(passed, bool):
                raise TypeError("pass is not a boolean")
            s = Score(
                1.0 if passed else 0.0,
                passed,
                str(answer.get("reason", "")),
                0.0,
                (time.monotonic() - t) * 1000,
            )
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            raise JudgeError(
                f"unusable judge answer ({type(e).__name__}: {e}): {raw[:200]!r}"
            ) from e
        self._cache[prompt] = s
        return s


def agreement(
    judge: list[bool], human: list[bool], *, resamples: int = 5000, seed: int = 0
) -> dict[str, Any]:
    """True-positive rate, true-negative rate and Cohen's kappa of judge against human labels."""
    if len(judge) != len(human) or not judge:
        raise ValueError("need the same non-zero number of labels")
    import random

    def calc(j: list[bool], h: list[bool]) -> tuple[float, float, float]:
        tp = sum(a and b for a, b in zip(j, h, strict=True))
        tn = sum((not a) and (not b) for a, b in zip(j, h, strict=True))
        pos, neg, n = sum(h), len(h) - sum(h), len(h)
        po = (tp + tn) / n
        pe = (sum(j) * pos + (n - sum(j)) * neg) / (n * n)
        kappa = 1.0 if pe == 1 else (po - pe) / (1 - pe)
        return (tp / pos if pos else float("nan"), tn / neg if neg else float("nan"), kappa)

    tpr, tnr, kappa = calc(judge, human)
    rng = random.Random(seed)
    n = len(judge)
    ks = []
    for _ in range(resamples):
        idx = [rng.randrange(n) for _ in range(n)]
        ks.append(calc([judge[i] for i in idx], [human[i] for i in idx])[2])
    ks.sort()
    return {
        "n": n, "tpr": tpr, "tnr": tnr, "kappa": kappa,
        "kappa_ci": (ks[int(0.025 * resamples)], ks[int(0.975 * resamples) - 1]),
        "agreement": sum(a == b for a, b in zip(judge, human, strict=True)) / n,
        "wilson_agreement": stats.wilson(sum(a == b for a, b in zip(judge, human, strict=True)), n),
    }  # fmt: skip
