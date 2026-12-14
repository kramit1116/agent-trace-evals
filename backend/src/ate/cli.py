"""`ate` command line. `ate gate base.json cand.json` exits 0 on pass, 1 on fail, 2 when it refuses."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

from . import gate


def load_run(ref: str, server: str | None, key: str | None) -> dict[str, Any]:
    """A run is a JSON file, or (with --server) the number of a run stored on the server."""
    if server:
        r = httpx.get(
            f"{server.rstrip('/')}/api/runs/{ref}",
            headers={"authorization": f"Bearer {key}"},
            timeout=60,
        )
        r.raise_for_status()
        run: dict[str, Any] = r.json()
        return run
    loaded: dict[str, Any] = json.loads(Path(ref).read_text())
    return loaded


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ate")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gate", help="compare a candidate run with a baseline run (JSON files)")
    g.add_argument("baseline", help="run file, or run number with --server")
    g.add_argument("candidate")
    g.add_argument(
        "--server", default=os.environ.get("ATE_SERVER"), help="API base URL (env ATE_SERVER)"
    )
    g.add_argument("--key", default=os.environ.get("ATE_API_KEY"), help="API key (env ATE_API_KEY)")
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
        if a.server and not a.key:
            print("gate refused: --server needs --key or ATE_API_KEY", file=sys.stderr)
            return 2
        report = gate.compare(
            load_run(a.baseline, a.server, a.key), load_run(a.candidate, a.server, a.key),
            metrics=a.metric, margin=a.margin, alpha=a.alpha, min_items=a.min_items, strict=a.strict,
        )  # fmt: skip
    except gate.GateRefused as e:
        print(f"gate refused: {e}", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError) as e:
        # Not a verdict: an unreadable file, an unreachable or refusing server, a malformed run.
        # Exit 2 so that "the candidate is worse" (1) is never confused with "could not check".
        print(f"gate could not run: {type(e).__name__}: {e}", file=sys.stderr)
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
