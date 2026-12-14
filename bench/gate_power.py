"""False-alarm rate and power of the release gate on simulated paired pass/fail data (design section 8).

usage (from backend/): uv run python ../bench/gate_power.py --out ../results/gate-power-DATE.json
Each simulated item has its own pass probability, so baseline and candidate runs are paired but not equal.
The candidate's pass probability is the baseline's minus `drop` (in absolute points), floored at 0.
margin is 0: any supported drop fails. Alpha 0.05.
"""

from __future__ import annotations

import argparse
import json
import platform
import random
import subprocess
from datetime import UTC, datetime
from multiprocessing import Pool

from ate import gate

ALPHA, MARGIN, RESAMPLES = 0.05, 0.0, 1000


def one(args: tuple[int, float, int]) -> bool:
    n, drop, seed = args
    rng = random.Random(seed)
    # per-item pass probability around 0.8 (some items easy, some hard)
    base_p = [min(1.0, max(0.0, rng.betavariate(4, 1))) for _ in range(n)]
    base = {f"i{k}": float(rng.random() < p) for k, p in enumerate(base_p)}
    cand = {f"i{k}": float(rng.random() < max(0.0, p - drop)) for k, p in enumerate(base_p)}
    a = {"dataset": "d@1", "versions": {"m": "1"}, "scores": {"m": base}}
    b = {"dataset": "d@1", "versions": {"m": "1"}, "scores": {"m": cand}}
    return (
        gate.compare(a, b, margin=MARGIN, alpha=ALPHA, resamples=RESAMPLES, seed=seed)["decision"]
        == "fail"
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--sims", type=int, default=200)
    a = ap.parse_args()
    out: dict[str, object] = {}
    with Pool() as pool:
        table = {}
        for n in (100, 300, 1000):
            row = {}
            for drop in (0.0, 0.01, 0.02, 0.05, 0.10):
                fails = sum(
                    pool.map(one, [(n, drop, 1000 * n + s) for s in range(a.sims)], chunksize=5)
                )
                row[f"{int(drop * 100)}pt"] = round(fails / a.sims, 3)
                print(n, drop, fails / a.sims, flush=True)
            table[str(n)] = row
    commit = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    out = {
        "what": "fraction of simulations in which the gate FAILED the candidate; the 0pt column is the false-alarm rate",
        "alpha": ALPHA, "margin": MARGIN, "resamples": RESAMPLES, "simulations_per_cell": a.sims,
        "rates": table, "date": datetime.now(UTC).strftime("%Y-%m-%d"), "commit": commit,
        "hardware": f"{__import__('os').cpu_count()} vCPU cloud VM, {platform.platform()}",
    }  # fmt: skip
    json.dump(out, open(a.out, "w"), indent=2)


if __name__ == "__main__":
    main()
