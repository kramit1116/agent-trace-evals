"""Check a judge against labels that are known without a person: ground-truth agreement.

usage (from backend/):
  uv run python ../bench/judge_ground_truth.py --provider recorded           # replay results/judge-recording.json
  ANTHROPIC_API_KEY=... CLAUDE_MAX_USD=0.5 uv run python ../bench/judge_ground_truth.py --provider anthropic

Task: a rubric the judge must apply to structured data. Each item is one recorded audit of a synthetic invoice
(fixtures/invoice-audit): the expected error codes, the codes a reader reported, and the question "do the
reported codes equal the expected ones, ignoring order?". The true answer is a set comparison, so the label is
known without a person. This measures whether the judge follows an explicit rubric. It does NOT measure
agreement with humans on subjective quality, and the items are synthetic.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from ate import judge
from ate.evaluators import Item

ROOT = Path(__file__).resolve().parents[1]
RUBRIC = (
    "The answer lists the error codes an invoice audit reported. Pass only if the reported codes are exactly the "
    "same set as the codes in the reference (order and repeats do not matter). A missing code or an extra code is a fail."
)
READERS = ["claude", "local", "cascade", "rules"]


def build_items(per_reader: int, seed: int) -> list[tuple[Item, list[str], bool]]:
    rng = random.Random(seed)
    out = []
    for r in READERS:
        d = json.loads((ROOT / f"fixtures/invoice-audit/test-{r}.items.json").read_text())
        rows = sorted(d["items"], key=lambda x: x["id"])
        for row in rng.sample(rows, min(per_reader, len(rows))):
            expected, reported = sorted(set(row["expected"])), sorted(set(row["reported"]))
            item = Item(id=f"{r}/{row['id']}", input={"invoice": row["id"]}, reference=expected)
            out.append((item, reported, expected == reported))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", choices=["recorded", "anthropic"], default="recorded")
    ap.add_argument("--model", default="claude-haiku-5-5")
    ap.add_argument("--per-reader", type=int, default=40)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--price-in", type=float, default=0.10, help="USD per million input tokens")
    ap.add_argument("--price-out", type=float, default=0.50)
    ap.add_argument("--recording", default=str(ROOT / "results/judge-recording.json"))
    ap.add_argument("--out", default=str(ROOT / "results/judge-ground-truth.json"))
    a = ap.parse_args()

    prov: judge.Provider
    if a.provider == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            print("ANTHROPIC_API_KEY is not set", file=sys.stderr)
            return 2
        prov = judge.AnthropicProvider(
            key, a.model, max_usd=float(os.environ.get("CLAUDE_MAX_USD", "0.5")),
            usd_per_mtok=(a.price_in, a.price_out), record_to=a.recording,
        )  # fmt: skip
    else:
        prov = judge.RecordedProvider(a.recording, model=a.model)
    j = judge.Judge("rubric_followed", RUBRIC, prov)

    verdicts: list[bool] = []
    truth: list[bool] = []
    rows = []
    errors = 0
    for item, reported, true_pass in build_items(a.per_reader, a.seed):
        try:
            s = j.score(item, reported)
        except judge.JudgeError as e:
            errors += 1  # reported and left out of the agreement
            rows.append({"id": item.id, "error": str(e)[:200]})
            continue
        verdicts.append(bool(s.passed))
        truth.append(true_pass)
        rows.append(
            {"id": item.id, "truth": true_pass, "judge": bool(s.passed), "reason": s.explanation}
        )
    result = {
        "what": "judge vs ground truth (set equality of error codes), synthetic invoices, no human labels",
        "date": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "commit": subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                                 cwd=ROOT).stdout.strip(),
        "judge": {"name": j.name, "version": j.version, "model": a.model, "provider": a.provider},
        "items": len(rows), "scored": len(verdicts), "judge_errors": errors,
        "truth_pass_share": sum(truth) / len(truth) if truth else None,
        "agreement": judge.agreement(verdicts, truth) if len(verdicts) >= 2 else None,
        "rows": rows,
    }  # fmt: skip
    if isinstance(prov, judge.AnthropicProvider):
        result["usage"] = {"calls": prov.calls, "input_tokens": prov.input_tokens,
                           "output_tokens": prov.output_tokens, "usd": round(prov.spent_usd, 4),
                           "price_usd_per_mtok": [a.price_in, a.price_out]}  # fmt: skip
    Path(a.out).write_text(json.dumps(result, indent=1))
    print(json.dumps({k: v for k, v in result.items() if k != "rows"}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
