"""Upload the recorded invoice-audit-agent dataset and runs to a running server, print the run numbers.

usage: python3 bench/upload_dogfood.py http://localhost:8080 <api key>
Standard library only. Items and per-invoice scores come from fixtures/invoice-audit/ (recorded, synthetic).
Prints `baseline=N`, `same=N` (a second upload of the baseline's scores) and `worse=N` (the rules reader), and
appends the same lines to $GITHUB_OUTPUT when it is set.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

FIX = Path(__file__).resolve().parents[1] / "fixtures/invoice-audit"


def post(server: str, key: str, path: str, body: dict) -> dict:
    req = urllib.request.Request(
        server.rstrip("/") + path,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"content-type": "application/json", "authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def main() -> None:
    server, key = sys.argv[1], sys.argv[2]
    items = json.loads((FIX / "test-claude.items.json").read_text())["items"]
    ds = post(server, key, "/api/datasets", {
        "name": "invoice-audit-test",
        "items": [{"id": i["id"], "input": {"layout": i["layout"]}, "reference": i["expected"]} for i in items],
    })  # fmt: skip
    ref = ds["dataset"]
    out = {}
    for label, reader in (("baseline", "claude"), ("same", "claude"), ("worse", "rules")):
        run = json.loads((FIX / f"run-{reader}.json").read_text())
        scores = {
            m: {i: {"value": v, "passed": v >= 0.5} for i, v in per_item.items()}
            for m, per_item in run["scores"].items()
        }
        out[label] = post(server, key, "/api/runs", {
            "dataset": ref, "label": f"{label}: {reader} reader", "versions": run["versions"], "scores": scores,
        })["run"]  # fmt: skip
    lines = [f"{k}={v}" for k, v in out.items()]
    print("\n".join(lines))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
