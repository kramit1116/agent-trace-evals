"""Redaction applied before anything is queued or written."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

DEFAULT_KEY_PATTERNS = (
    "authorization",
    "cookie",
    "password",
    "api_key",
    "apikey",
    "secret",
    "token",
)
CONTENT_KEYS = ("gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.system_instructions")

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}")),
    ("email", re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")),
    ("pan", re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")),
    ("card", re.compile(r"\b(?:\d[ \-]?){13,19}\b")),
]


def _segments(name: str) -> list[str]:
    """Split a key into lower-case words: `db_password`, `x-api-key`, `apiKey` and `a.b` all split."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
    return [p for p in re.split(r"[^A-Za-z0-9]+", spaced.lower().replace(" ", "_")) if p]


def _has_run(words: list[str], run: list[str]) -> bool:
    n = len(run)
    return any(words[i : i + n] == run for i in range(len(words) - n + 1))


def luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


@dataclass(frozen=True)
class RedactionRules:
    key_patterns: tuple[str, ...] = DEFAULT_KEY_PATTERNS
    keep_content: bool = True
    extra_patterns: tuple[tuple[str, str], ...] = field(default_factory=tuple)

    def scrub_text(self, text: str) -> str:
        for name, pat in _PATTERNS:
            if name == "card":
                text = pat.sub(
                    lambda m: (
                        "[redacted:card]"
                        if luhn_ok(re.sub(r"\D", "", m.group(0)))
                        and 13 <= len(re.sub(r"\D", "", m.group(0))) <= 19
                        else m.group(0)
                    ),
                    text,
                )
            else:
                text = pat.sub(f"[redacted:{name}]", text)
        for name, raw in self.extra_patterns:
            text = re.sub(raw, f"[redacted:{name}]", text)
        return text

    def is_secret_key(self, key: str) -> bool:
        """True when a whole word of the key (or run of words) names a secret.

        `max_tokens` is not secret: the word is `tokens`, not `token`. `db_password` is.
        """
        if key.lower().startswith("gen_ai.usage."):
            return False
        words = _segments(key)
        return any(_has_run(words, _segments(p)) for p in self.key_patterns)

    def apply(self, attrs: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in attrs.items():
            if self.is_secret_key(key):
                continue
            if key in CONTENT_KEYS and not self.keep_content:
                raw = str(value)
                out[key + ".length"] = len(raw)
                out[key + ".sha256"] = hashlib.sha256(raw.encode()).hexdigest()
                continue
            out[key] = self._value(value)
        return out

    def _value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.scrub_text(value)
        if isinstance(value, list):
            return [self._value(v) for v in value]
        if isinstance(value, dict):
            return {k: self._value(v) for k, v in value.items() if not self.is_secret_key(k)}
        return value
