"""Datasets, runs, comparison and labelling over HTTP. Needs Postgres (POSTGRES_DSN)."""

import os

import psycopg
import pytest
from fastapi.testclient import TestClient

from ate.api import create_api
from ate.app import key_hash
from ate.store import Store

DSN = os.environ.get("POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="POSTGRES_DSN not set")
H = {"authorization": "Bearer k1"}
H2 = {"authorization": "Bearer k2"}


class NoCH:
    def rows(self, sql, params):
        return [{"ok": 1}]


@pytest.fixture
def c():
    with psycopg.connect(DSN or "", autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    st = Store(DSN or "")
    st.migrate()
    for p in ("p1", "p2"):
        st.create_project(p)
    st.add_key("p2", "k2", "api")
    return TestClient(create_api(NoCH(), {key_hash("k1"): "p1"}, st))


def items(n=40):
    return [{"id": f"i{k}", "input": f"doc {k}", "reference": {"total": k}} for k in range(n)]


def make_run(c, ref, label, passes):
    scores = {
        "exact": {
            f"i{k}": {"value": 1.0 if ok else 0.0, "passed": ok} for k, ok in enumerate(passes)
        }
    }
    r = c.post(
        "/api/runs",
        headers=H,
        json={"dataset": ref, "label": label, "versions": {"exact": "1"}, "scores": scores},
    )
    assert r.status_code == 200, r.text
    return r.json()["run"]


def test_auth_and_database_keys(c):
    assert c.get("/api/datasets").status_code == 401
    assert c.get("/api/datasets", headers=H2).status_code == 200  # a key stored in Postgres works
    assert c.get("/api/datasets", headers={"authorization": "Bearer nope"}).status_code == 401


def test_dataset_runs_and_comparison_flag_the_worse_items(c):
    ref = c.post("/api/datasets", headers=H, json={"name": "inv", "items": items()}).json()[
        "dataset"
    ]
    assert (
        c.post("/api/datasets", headers=H, json={"name": "inv", "items": items()}).json()["dataset"]
        == ref
    )
    assert c.get("/api/datasets", headers=H2).json()["datasets"] == []  # project isolation
    base = make_run(c, ref, "base", [True] * 40)
    cand = make_run(c, ref, "cand", [k >= 10 for k in range(40)])
    r = c.get("/api/compare", headers=H, params={"base": base, "cand": cand}).json()
    assert r["decision"] == "fail"
    assert len(r["worse_items"]) == 10 and r["worse_items"][0]["baseline"] == 1.0
    same = c.get("/api/compare", headers=H, params={"base": base, "cand": base}).json()
    assert same["decision"] == "pass"
    assert c.get("/api/runs", headers=H).json()["runs"][0]["label"] == "cand"
    assert c.get(f"/api/runs/{base}", headers=H2).status_code == 404


def test_bad_inputs(c):
    assert (
        c.post(
            "/api/datasets", headers=H, json={"name": "bad name!", "items": items(1)}
        ).status_code
        == 422
    )
    assert c.post("/api/datasets", headers=H, json={"name": "x", "items": []}).status_code == 422
    dup = items(2) + items(1)
    assert c.post("/api/datasets", headers=H, json={"name": "x", "items": dup}).status_code == 422
    r = c.post("/api/runs", headers=H, json={"dataset": "x@none", "versions": {}, "scores": {}})
    assert r.status_code == 409
    ref = c.post("/api/datasets", headers=H, json={"name": "inv", "items": items(3)}).json()[
        "dataset"
    ]
    bad = {"exact": {"i0": {"value": 2.0}}}
    assert (
        c.post(
            "/api/runs", headers=H, json={"dataset": ref, "versions": {"exact": "1"}, "scores": bad}
        ).status_code
        == 422
    )


def test_compare_refuses_runs_on_different_datasets(c):
    a = c.post("/api/datasets", headers=H, json={"name": "inv", "items": items(40)}).json()[
        "dataset"
    ]
    b = c.post("/api/datasets", headers=H, json={"name": "inv", "items": items(41)}).json()[
        "dataset"
    ]
    r1, r2 = make_run(c, a, "a", [True] * 40), make_run(c, b, "b", [True] * 41)
    assert c.get("/api/compare", headers=H, params={"base": r1, "cand": r2}).status_code == 409


def test_labelling_hides_the_judge_verdict_and_reports_agreement(c):
    tasks = [
        {
            "item_key": f"k{n}",
            "payload": {"output": f"o{n}"},
            "judge_pass": n % 2 == 0,
            "ground_truth": n % 4 != 0,
        }
        for n in range(8)
    ]
    q = {"judge_name": "j", "judge_version": "1-x"}
    assert c.post("/api/labels/tasks", headers=H, params=q, json=tasks).json() == {"added": 8}
    seen = []
    while True:
        t = c.get("/api/labels/next", headers=H, params=q).json()
        if t["item_key"] is None:
            break
        assert "judge_pass" not in t and "judge_pass" not in str(t["payload"])
        seen.append(t["item_key"])
        truth = int(t["item_key"][1:]) % 4 != 0
        assert (
            c.post(
                "/api/labels",
                headers=H,
                json={
                    "judge": "j",
                    "judge_version": "1-x",
                    "item_key": t["item_key"],
                    "human_pass": truth,
                    "labeler": "me",
                },
            ).status_code
            == 200
        )
    assert sorted(seen) == [f"k{n}" for n in range(8)]  # each item once
    a = c.get("/api/judges/agreement", headers=H, params=q).json()
    assert a["status"] == "ok" and a["n"] == 8
    assert a["kappa"] == pytest.approx(
        -0.5
    )  # worked by hand: po 0.25, pe 0.5 (the test judge is anti-correlated)
    gt = c.get("/api/judges/agreement", headers=H, params={**q, "source": "ground_truth"}).json()
    assert gt["source"] == "ground_truth" and gt["n"] == 8
    pending = c.get(
        "/api/judges/agreement", headers=H, params={"judge_name": "other", "judge_version": "1"}
    ).json()
    assert pending["status"] == "pending"
    assert (
        c.post(
            "/api/labels",
            headers=H,
            json={"judge": "j", "judge_version": "1-x", "item_key": "nope", "human_pass": True},
        ).status_code
        == 404
    )
