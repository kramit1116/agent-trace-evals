"""Needs Postgres: set POSTGRES_DSN to an empty database. Skipped otherwise."""

import os

import psycopg
import pytest

from ate import datasets, gate
from ate.evaluators import Item
from ate.store import Conflict, Store

DSN = os.environ.get("POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="POSTGRES_DSN not set")


@pytest.fixture
def store():
    with psycopg.connect(DSN or "", autocommit=True) as c:
        c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    s = Store(DSN or "")
    s.migrate()
    s.create_project("p1")
    s.create_project("p2")
    return s


def ds(n=3, name="inv"):
    return datasets.make(
        name, [Item(f"i{k}", {"text": f"doc {k}"}, {"total": k}) for k in range(n)]
    )


def test_migrate_twice_is_harmless(store):
    store.migrate()


def test_keys_hold_hashes_only_and_revocation_works(store):
    store.add_key("p1", "secret-key-123", "ingest")
    assert store.keys("ingest") == {__import__("ate.store").store.key_hash("secret-key-123"): "p1"}
    assert store.keys("api") == {}
    with psycopg.connect(DSN or "") as c:
        assert "secret-key-123" not in str(c.execute("SELECT * FROM api_keys").fetchall())
    store.revoke_key("secret-key-123")
    assert store.keys("ingest") == {}


def test_dataset_round_trip_and_same_content_same_version(store):
    d = ds()
    assert store.save_dataset("p1", d) == d.ref()
    assert store.save_dataset("p1", d) == d.ref()  # again: no error, no duplicate
    back = store.load_dataset("p1", d.ref())
    assert (
        back is not None and back.version == d.version and back.items[1].reference == {"total": 1}
    )
    assert store.load_dataset("p2", d.ref()) is None  # another project cannot see it
    assert store.list_datasets("p1")[0]["items"] == 3


def test_versions_are_immutable_in_the_database(store):
    d = ds()
    store.save_dataset("p1", d)
    with psycopg.connect(DSN or "", autocommit=True) as c:
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            c.execute("UPDATE dataset_items SET input = '{}'")
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            c.execute("DELETE FROM dataset_items WHERE item_id = 'i0'")
    edited = d.with_items(add=[Item("i0", {"text": "changed"}, {"total": 0})])
    store.save_dataset("p1", edited)
    assert store.load_dataset("p1", d.ref()) is not None  # the old version is untouched
    assert edited.version != d.version


def test_tampered_content_is_detected(store):
    d = ds()
    store.save_dataset("p1", d)
    with psycopg.connect(DSN or "", autocommit=True) as c:
        c.execute("ALTER TABLE dataset_items DISABLE TRIGGER dataset_items_immutable")
        c.execute("UPDATE dataset_items SET reference = '{\"total\": 99}' WHERE item_id = 'i0'")
    with pytest.raises(Conflict, match="content hash"):
        store.load_dataset("p1", d.ref())


def test_runs_feed_the_gate(store):
    d = ds(40)
    store.save_dataset("p1", d)
    ok = {i.id: {"value": 1.0, "passed": True} for i in d.items}
    bad = {
        i.id: {"value": 0.0 if n < 12 else 1.0, "passed": n >= 12} for n, i in enumerate(d.items)
    }
    a = store.save_run("p1", d.ref(), {"m": "1"}, {"m": ok}, "base")
    b = store.save_run("p1", d.ref(), {"m": "1"}, {"m": bad}, "worse")
    ra, rb = store.get_run("p1", a), store.get_run("p1", b)
    assert ra and rb and store.get_run("p2", a) is None
    assert gate.compare(ra, rb, margin=0.02)["decision"] == "fail"
    assert [r["label"] for r in store.list_runs("p1")] == ["worse", "base"]
    assert store.list_runs("p1")[0]["items"] == 40


def test_run_for_unknown_dataset_or_bad_score_is_refused(store):
    with pytest.raises(Conflict):
        store.save_run("p1", "inv@nope", {"m": "1"}, {"m": {"i": {"value": 1.0}}})
    d = ds()
    store.save_dataset("p1", d)
    with pytest.raises(psycopg.errors.CheckViolation):
        store.save_run("p1", d.ref(), {"m": "1"}, {"m": {"i0": {"value": 1.5}}})
    assert store.list_runs("p1") == []  # the failed run left nothing behind


def test_labels_upsert_per_source(store):
    store.add_label("p1", "j", "1-abc", "k1", True, True, "human", "amit")
    store.add_label("p1", "j", "1-abc", "k1", False, True, "human", "amit")  # changed my mind
    store.add_label("p1", "j", "1-abc", "k1", True, True, "ground_truth")
    h = store.labels("p1", "j", "1-abc", "human")
    assert [(r["human_pass"], r["judge_pass"]) for r in h] == [(False, True)]
    assert len(store.labels("p1", "j", "1-abc", "ground_truth")) == 1
