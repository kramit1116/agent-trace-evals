import json
import random

import pytest

from ate import cli, gate


def run(scores: dict[str, list[float]], ds="inv@abc", ver="1"):
    return {
        "dataset": ds,
        "versions": {m: ver for m in scores},
        "scores": {m: {f"i{k:04d}": v for k, v in enumerate(vals)} for m, vals in scores.items()},
    }


def bernoulli_pair(rng, n, p_base, p_cand):
    """Per-item pass probabilities differ by item, so the runs are paired and not independent."""
    q = [rng.random() for _ in range(n)]
    base = [1.0 if rng.random() < min(1, x * 2 * p_base) else 0.0 for x in q]
    cand = [1.0 if rng.random() < min(1, x * 2 * p_cand) else 0.0 for x in q]
    return base, cand


def test_refuses_different_dataset_or_evaluator_version():
    a = run({"m": [1.0] * 40})
    with pytest.raises(gate.GateRefused, match="dataset"):
        gate.compare(a, run({"m": [1.0] * 40}, ds="inv@other"))
    with pytest.raises(gate.GateRefused, match="version"):
        gate.compare(a, run({"m": [1.0] * 40}, ver="2"))
    with pytest.raises(gate.GateRefused, match="same items"):
        gate.compare(a, run({"m": [1.0] * 41}))
    with pytest.raises(gate.GateRefused, match="missing"):
        gate.compare(a, a, metrics=["nope"])


def test_clear_drop_fails_and_same_run_passes():
    rng = random.Random(1)
    base = [1.0 if rng.random() < 0.9 else 0.0 for _ in range(200)]
    worse = [b if rng.random() < 0.6 else 0.0 for b in base]  # about 36% of passes lost
    r = gate.compare(run({"m": base}), run({"m": worse}), margin=0.02)
    assert (
        r["decision"] == "fail"
        and r["metrics"][0]["test"] != ""
        and r["metrics"][0]["mean_diff"] < -0.2
    )
    same = gate.compare(run({"m": base}), run({"m": list(base)}), margin=0.02)
    assert same["decision"] == "pass"


def test_too_few_items_is_inconclusive_not_a_verdict():
    r = gate.compare(run({"m": [1.0] * 10}), run({"m": [0.0] * 10}))
    assert r["decision"] == "pass" and "inconclusive" in r["warnings"][0]
    assert (
        gate.compare(run({"m": [1.0] * 10}), run({"m": [0.0] * 10}), strict=True)["decision"]
        == "fail"
    )


def test_small_real_drop_inside_margin_is_not_a_failure():
    rng = random.Random(2)
    base, cand = bernoulli_pair(
        rng, 400, 0.5, 0.49
    )  # about a one point drop, margin is five points
    assert gate.compare(run({"m": base}), run({"m": cand}), margin=0.05)["decision"] != "fail"


def test_a_a_false_alarm_rate_is_at_most_alpha():
    """Two re-runs of the same version: the gate must fail at most alpha of the time (margin 0)."""
    rng = random.Random(3)
    sims, alpha = 150, 0.05
    fails = 0
    for s in range(sims):
        a, b = bernoulli_pair(rng, 120, 0.5, 0.5)
        r = gate.compare(
            run({"m": a}), run({"m": b}), margin=0.0, alpha=alpha, resamples=300, seed=s
        )
        fails += r["decision"] == "fail"
    se = (alpha * (1 - alpha) / sims) ** 0.5
    assert fails / sims <= alpha + 2 * se, fails


def test_holm_across_metrics_controls_false_alarms():
    rng = random.Random(4)
    fails = 0
    for s in range(60):
        scores_a, scores_b = {}, {}
        for m in ("a", "b", "c", "d"):
            scores_a[m], scores_b[m] = bernoulli_pair(rng, 100, 0.5, 0.5)
        r = gate.compare(run(scores_a), run(scores_b), margin=0.0, resamples=300, seed=s)
        fails += r["decision"] == "fail"
    assert fails / 60 <= 0.05 + 2 * (0.05 * 0.95 / 60) ** 0.5, fails


def test_cli_exit_codes_and_report(tmp_path, capsys):
    base = run({"field_f1": [1.0] * 100})
    bad = run({"field_f1": [0.0] * 20 + [1.0] * 80})
    (tmp_path / "b.json").write_text(json.dumps(base))
    (tmp_path / "c.json").write_text(json.dumps(bad))
    (tmp_path / "d.json").write_text(json.dumps(run({"field_f1": [1.0] * 100}, ds="other@1")))
    summ = tmp_path / "summary.md"
    assert (
        cli.main(
            ["gate", str(tmp_path / "b.json"), str(tmp_path / "c.json"), "--summary", str(summ)]
        )
        == 1
    )
    out = capsys.readouterr().out
    assert "FAIL" in out and "field_f1" in out
    assert "| field_f1 | fail |" in summ.read_text()
    assert cli.main(["gate", str(tmp_path / "b.json"), str(tmp_path / "b.json")]) == 0
    assert cli.main(["gate", str(tmp_path / "b.json"), str(tmp_path / "d.json")]) == 2


def test_cli_reads_runs_from_a_server(monkeypatch, capsys):
    base = run({"m": [1.0] * 60})
    bad = run({"m": [0.0] * 20 + [1.0] * 40})
    store = {"1": base, "2": bad}
    seen = []

    def fake_get(url, headers, timeout):
        seen.append((url, headers["authorization"]))

        class R:
            def raise_for_status(self):
                pass

            def json(self):
                return store[url.rsplit("/", 1)[1]]

        return R()

    import httpx

    monkeypatch.setattr(httpx, "get", fake_get)
    assert cli.main(["gate", "1", "2", "--server", "http://x/", "--key", "k"]) == 1
    assert seen[0] == ("http://x/api/runs/1", "Bearer k")
    assert cli.main(["gate", "1", "2", "--server", "http://x"]) == 2  # no key


def test_cli_exits_2_when_it_cannot_check(tmp_path, capsys):
    from ate import cli

    good = tmp_path / "ok.json"
    good.write_text('{"versions": {}}')
    bad_shape = tmp_path / "bad.json"
    bad_shape.write_text('{"no": "versions"}')
    not_json = tmp_path / "x.json"
    not_json.write_text("{{")
    assert cli.main(["gate", str(tmp_path / "nope.json"), str(tmp_path / "nope2.json")]) == 2
    assert cli.main(["gate", str(bad_shape), str(bad_shape)]) == 2
    assert cli.main(["gate", str(not_json), str(not_json)]) == 2
    assert cli.main(["gate", "1", "2", "--server", "http://127.0.0.1:9", "--key", "x"]) == 2
    assert "gate could not run" in capsys.readouterr().err
