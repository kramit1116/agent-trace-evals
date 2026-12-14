"""The gate on recorded invoice-audit-agent results (synthetic invoices, recorded by that project)."""

import json
from pathlib import Path

from ate import gate

D = Path(__file__).resolve().parents[2] / "fixtures/invoice-audit"


def run(name):
    return json.loads((D / f"run-{name}.json").read_text())


def test_gate_fails_the_worse_readers_and_passes_identical_runs():
    assert gate.compare(run("claude"), run("rules"))["decision"] == "fail"
    assert gate.compare(run("claude"), run("local"))["decision"] == "fail"
    assert gate.compare(run("claude"), run("claude"))["decision"] == "pass"
    assert gate.compare(run("local"), run("cascade"))["decision"] == "pass"
