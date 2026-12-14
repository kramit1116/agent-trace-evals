"""Token prices, in US dollars per million tokens. Edit `prices.json` or set ATE_PRICES to a file path.

The numbers in the bundled file are placeholders for demo traces, not a quote of any provider's price list.
Spans whose model has no entry get no cost (shown as unknown, never as zero).
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

DEFAULT = Path(__file__).with_name("prices.json")


@lru_cache(maxsize=1)
def load() -> dict[str, tuple[float, float]]:
    path = Path(os.environ.get("ATE_PRICES", DEFAULT))
    raw = json.loads(path.read_text())
    return {m: (float(v["input"]), float(v["output"])) for m, v in raw["models"].items()}


def cost(model: str, input_tokens: int | None, output_tokens: int | None) -> float | None:
    p = load().get(model)
    if p is None or (input_tokens is None and output_tokens is None):
        return None
    return ((input_tokens or 0) * p[0] + (output_tokens or 0) * p[1]) / 1_000_000
