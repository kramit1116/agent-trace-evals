"""`ate` command line. `ate gate base.json cand.json` exits 0 on pass, 1 on fail, 2 when it refuses."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import gate


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ate")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gate", help="compare a candidate run with a baseline run (JSON files)")
    g.add_argument("baseline")
    g.add_argument("candidate")
    g.add_argument(
        "--metric", action="append", help="repeat for several metrics; default all in common"
    )
    g.add_argument("--margin", type=float, default=0.02, help="allowed drop in the mean score")
    g.add_argument("--alpha", type=float, default=0.05)
    g.add_argument("--min-items", type=int, default=30)
    g.add_argument(
        "--strict", action="store_true", help="treat an inconclusive result as a failure"
    )
    g.add_argument("--json", dest="json_out", help="also write the report to this file")
    g.add_argument("--summary", help="append a Markdown table to this file (GITHUB_STEP_SUMMARY)")
    a = ap.parse_args(argv)
    try:
        report = gate.compare(
            json.loads(Path(a.baseline).read_text()), json.loads(Path(a.candidate).read_text()),
            metrics=a.metric, margin=a.margin, alpha=a.alpha, min_items=a.min_items, strict=a.strict,
        )  # fmt: skip
    except gate.GateRefused as e:
        print(f"gate refused: {e}", file=sys.stderr)
        return 2
    print(gate.render(report))
    if a.json_out:
        Path(a.json_out).write_text(json.dumps(report, indent=2))
    if a.summary:
        with open(a.summary, "a") as f:
            f.write(
                f"### Release gate: {report['decision'].upper()}\n\n| metric | verdict | n | baseline | candidate | diff | p (Holm) |\n|---|---|---|---|---|---|---|\n"
            )
            f.writelines(f"| {m['metric']} | {m['decision']} | {m['n']} | {m['baseline_mean']:.3f} | {m['candidate_mean']:.3f} | {m['mean_diff']:+.3f} | {m['p_adjusted']:.4f} |\n" for m in report["metrics"])  # fmt: skip
    return 1 if report["decision"] == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main())
