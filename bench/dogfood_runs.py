"""Turn the recorded per-invoice results of invoice-audit-agent into gate runs, and gate them.

usage (from backend/): uv run python ../bench/dogfood_runs.py <invoice-audit-agent/results dir>
Reads test-{claude,local,cascade,rules}.json (150 synthetic test invoices each; recorded by that project, commit
537311e for local/cascade/rules and 5fdfe8e for claude), keeps only per-invoice outcomes in
fixtures/invoice-audit/, builds one run per reader with two metrics, and writes the gate reports to results/.

Metrics (both 0 or 1 per invoice, no model involved):
  reading_exact  every extracted field was right (`all_fields_right`)
  findings_exact the audit reported exactly the injected errors, no more and no fewer
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from ate import gate

ROOT = Path(__file__).resolve().parents[1]
READERS = ["claude", "local", "cascade", "rules"]


def main() -> None:
    src = Path(sys.argv[1])
    out = ROOT / "fixtures/invoice-audit"
    runs = {}
    for r in READERS:
        d = json.loads((src / f"test-{r}.json").read_text())
        items = [
            {"id": s["id"], "layout": s["layout"], "expected": sorted(s["expected"]), "reported": sorted(s["reported"]),
             "all_fields_right": s["all_fields_right"]}
            for s in d["samples"]
        ]  # fmt: skip
        (out / f"test-{r}.items.json").write_text(
            json.dumps({"run": d["run"], "items": items}, indent=1)
        )
        runs[r] = {
            "dataset": "invoice-audit-test@1",
            "versions": {"reading_exact": "1", "findings_exact": "1"},
            "scores": {
                "reading_exact": {i["id"]: float(i["all_fields_right"]) for i in items},
                "findings_exact": {i["id"]: float(i["expected"] == i["reported"]) for i in items},
            },
        }
        (out / f"run-{r}.json").write_text(json.dumps(runs[r]))
    pairs = [("claude", "local"), ("claude", "claude"), ("local", "cascade"), ("claude", "rules")]
    text = []
    for b, c in pairs:
        rep = gate.compare(runs[b], runs[c], margin=0.02)
        text.append(f"### baseline {b} -> candidate {c}\n{gate.render(rep)}\n")
    (ROOT / "results/dogfood-gate-2026-12-14.txt").write_text("\n".join(text))
    print("\n".join(text))


if __name__ == "__main__":
    main()
