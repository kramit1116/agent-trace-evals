import importlib.util
import json
from pathlib import Path

import pytest

from ate import judge

BENCH = Path(__file__).parents[2] / "bench" / "judge_ground_truth.py"


def load_bench():
    spec = importlib.util.spec_from_file_location("jgt", BENCH)
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_items_carry_a_label_that_is_a_set_comparison():
    bench = load_bench()
    items = bench.build_items(10, seed=1)
    assert len(items) == 40
    assert any(t for _, _, t in items) and any(not t for _, _, t in items)
    for item, reported, true_pass in items:
        assert true_pass == (sorted(item.reference) == reported)


def test_anthropic_provider_stops_at_the_spend_limit(monkeypatch):
    calls = []

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"usage": {"input_tokens": 1_000_000, "output_tokens": 0},
                    "content": [{"type": "text", "text": '{"pass": true, "reason": "x"}'}]}  # fmt: skip

    import httpx

    monkeypatch.setattr(httpx, "post", lambda *a, **k: calls.append(1) or R())
    p = judge.AnthropicProvider("k", "m", max_usd=0.15, usd_per_mtok=(0.10, 0.50))
    p.complete("a")
    p.complete("b")
    with pytest.raises(judge.SpendLimit):
        p.complete("c")
    assert len(calls) == 2 and p.spent_usd == pytest.approx(0.2)


def test_the_key_is_not_written_to_a_recording(tmp_path, monkeypatch):
    import httpx

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"usage": {"input_tokens": 1, "output_tokens": 1},
                    "content": [{"type": "text", "text": "ok"}]}  # fmt: skip

    monkeypatch.setattr(httpx, "post", lambda *a, **k: R())
    rec = tmp_path / "rec.json"
    judge.AnthropicProvider(
        "sk-secret-key", "m", max_usd=1, usd_per_mtok=(0, 0), record_to=rec
    ).complete("p")
    assert "sk-secret-key" not in rec.read_text()
    assert json.loads(rec.read_text())
