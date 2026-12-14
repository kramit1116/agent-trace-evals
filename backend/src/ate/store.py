"""Postgres: projects, keys, datasets, runs and labels. Spans live in ClickHouse."""

from __future__ import annotations

import hashlib
import json
from importlib import resources
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .datasets import DatasetVersion, make
from .evaluators import Item


class Conflict(Exception):
    pass


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class Store:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def _conn(self) -> psycopg.Connection[dict[str, Any]]:
        return psycopg.connect(self.dsn, row_factory=dict_row)

    def migrate(self) -> None:
        sql = resources.files("ate").joinpath("schema.sql").read_text()
        with self._conn() as c:
            c.execute("SELECT pg_advisory_xact_lock(724001)")  # several services may start at once
            c.execute(sql)

    def retention(self) -> dict[str, int]:
        with self._conn() as c:
            return {
                r["id"]: r["retention_days"]
                for r in c.execute("SELECT id, retention_days FROM projects")
            }

    def set_retention(self, project: str, days: int) -> None:
        with self._conn() as c:
            c.execute("UPDATE projects SET retention_days=%s WHERE id=%s", (days, project))

    # projects and keys
    def create_project(self, project_id: str, name: str = "") -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO projects (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (project_id, name or project_id),
            )

    def add_key(self, project_id: str, key: str, kind: str, label: str = "") -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO api_keys (key_hash, project_id, kind, label) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT DO NOTHING",
                (key_hash(key), project_id, kind, label),
            )

    def add_key_hash(self, project_id: str, hashed: str, kind: str, label: str = "") -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO api_keys (key_hash, project_id, kind, label) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT DO NOTHING",
                (hashed, project_id, kind, label),
            )

    def revoke_key(self, key: str) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE api_keys SET revoked_at = now() WHERE key_hash = %s", (key_hash(key),)
            )

    def keys(self, kind: str) -> dict[str, str]:
        """{key hash: project id} of the keys that are not revoked."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT key_hash, project_id FROM api_keys WHERE kind = %s AND revoked_at IS NULL",
                (kind,),
            ).fetchall()
        return {r["key_hash"]: r["project_id"] for r in rows}

    # datasets
    def save_dataset(
        self, project: str, ds: DatasetVersion, trace_ids: dict[str, str] | None = None
    ) -> str:
        """Store a version. Saving the same content again returns the same version and changes nothing."""
        with self._conn() as c:
            c.execute(
                "INSERT INTO datasets (project_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (project, ds.name),
            )
            cur = c.execute(
                "INSERT INTO dataset_versions (project_id, name, version) VALUES (%s, %s, %s)"
                " ON CONFLICT DO NOTHING RETURNING version",
                (project, ds.name, ds.version),
            )
            if cur.fetchone() is not None:
                with c.cursor() as w:
                    w.executemany(
                        "INSERT INTO dataset_items (project_id, name, version, item_id, input, reference, metadata, trace_id)"
                        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        [
                            (project, ds.name, ds.version, i.id, Jsonb(i.input), Jsonb(i.reference),
                             Jsonb(dict(i.metadata)), (trace_ids or {}).get(i.id))
                            for i in ds.items
                        ],
                    )  # fmt: skip
        return ds.ref()

    def load_dataset(self, project: str, ref: str) -> DatasetVersion | None:
        name, _, version = ref.partition("@")
        with self._conn() as c:
            rows = c.execute(
                "SELECT item_id, input, reference, metadata FROM dataset_items"
                " WHERE project_id=%s AND name=%s AND version=%s ORDER BY item_id",
                (project, name, version),
            ).fetchall()
        if not rows:
            return None
        ds = make(
            name, [Item(r["item_id"], r["input"], r["reference"], r["metadata"]) for r in rows]
        )
        if ds.version != version:  # stored content no longer matches its hash: refuse to use it
            raise Conflict(f"dataset {ref} does not match its content hash")
        return ds

    def list_datasets(self, project: str) -> list[dict[str, Any]]:
        with self._conn() as c:
            return c.execute(
                "SELECT v.name, v.version, v.created_at, count(i.item_id) AS items FROM dataset_versions v"
                " LEFT JOIN dataset_items i USING (project_id, name, version)"
                " WHERE v.project_id=%s GROUP BY v.name, v.version, v.created_at ORDER BY v.created_at DESC",
                (project,),
            ).fetchall()

    # runs
    def save_run(
        self, project: str, dataset: str, versions: dict[str, str], scores: dict[str, dict[str, dict[str, Any]]],
        label: str = "",
    ) -> int:  # fmt: skip
        """`scores` is metric -> item id -> {value, passed, explanation}. The dataset version must exist."""
        with self._conn() as c:
            name, _, version = dataset.partition("@")
            ok = c.execute(
                "SELECT 1 FROM dataset_versions WHERE project_id=%s AND name=%s AND version=%s",
                (project, name, version),
            ).fetchone()
            if not ok:
                raise Conflict(f"unknown dataset version {dataset}")
            run_id = c.execute(
                "INSERT INTO runs (project_id, dataset, label, versions) VALUES (%s, %s, %s, %s) RETURNING id",
                (project, dataset, label, Jsonb(versions)),
            ).fetchone()["id"]  # type: ignore[index]
            with c.cursor() as w:
                w.executemany(
                    "INSERT INTO run_scores (run_id, metric, item_id, value, passed, explanation)"
                    " VALUES (%s, %s, %s, %s, %s, %s)",
                    [
                        (run_id, m, i, s["value"], s.get("passed"), s.get("explanation", ""))
                        for m, items in scores.items()
                        for i, s in items.items()
                    ],
                )
        return int(run_id)

    def get_run(self, project: str, run_id: int) -> dict[str, Any] | None:
        """The run in the shape `gate.compare` takes."""
        with self._conn() as c:
            run = c.execute(
                "SELECT id, dataset, label, created_at, versions FROM runs WHERE id=%s AND project_id=%s",
                (run_id, project),
            ).fetchone()
            if run is None:
                return None
            rows = c.execute(
                "SELECT metric, item_id, value, passed, explanation FROM run_scores WHERE run_id=%s",
                (run_id,),
            ).fetchall()
        scores: dict[str, dict[str, float]] = {}
        details: dict[str, dict[str, Any]] = {}
        for r in rows:
            scores.setdefault(r["metric"], {})[r["item_id"]] = r["value"]
            details.setdefault(r["metric"], {})[r["item_id"]] = {
                "passed": r["passed"],
                "explanation": r["explanation"],
            }
        return {**run, "scores": scores, "details": details}

    def list_runs(self, project: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._conn() as c:
            return c.execute(
                "SELECT r.id, r.dataset, r.label, r.created_at, r.versions,"
                " (SELECT count(DISTINCT item_id) FROM run_scores s WHERE s.run_id = r.id) AS items"
                " FROM runs r WHERE project_id=%s ORDER BY id DESC LIMIT %s",
                (project, limit),
            ).fetchall()

    # judge labels
    def add_label(
        self, project: str, judge: str, judge_version: str, item_key: str, human_pass: bool,
        judge_pass: bool, source: str, labeler: str = "",
    ) -> None:  # fmt: skip
        with self._conn() as c:
            c.execute(
                "INSERT INTO labels (project_id, judge, judge_version, item_key, human_pass, judge_pass, source, labeler)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (project_id, judge, judge_version, item_key, source)"
                " DO UPDATE SET human_pass = EXCLUDED.human_pass, labeler = EXCLUDED.labeler, created_at = now()",
                (project, judge, judge_version, item_key, human_pass, judge_pass, source, labeler),
            )

    def labels(
        self, project: str, judge: str, judge_version: str, source: str
    ) -> list[dict[str, Any]]:
        with self._conn() as c:
            return c.execute(
                "SELECT item_key, human_pass, judge_pass FROM labels"
                " WHERE project_id=%s AND judge=%s AND judge_version=%s AND source=%s ORDER BY item_key",
                (project, judge, judge_version, source),
            ).fetchall()

    def add_label_tasks(
        self, project: str, judge: str, judge_version: str, tasks: list[dict[str, Any]]
    ) -> int:
        """Each task: {item_key, payload, judge_pass, ground_truth?}. Existing tasks are left alone."""
        with self._conn() as c, c.cursor() as w:
            w.executemany(
                "INSERT INTO label_tasks (project_id, judge, judge_version, item_key, payload, judge_pass, ground_truth)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                [
                    (
                        project,
                        judge,
                        judge_version,
                        t["item_key"],
                        Jsonb(t["payload"]),
                        t["judge_pass"],
                        t.get("ground_truth"),
                    )
                    for t in tasks
                ],
            )
            return w.rowcount

    def next_label_task(self, project: str, judge: str, judge_version: str) -> dict[str, Any]:
        """The next item a person has not labelled. The judge's verdict is NOT returned."""
        with self._conn() as c:
            row = c.execute(
                "SELECT t.item_key, t.payload FROM label_tasks t WHERE t.project_id=%s AND t.judge=%s AND t.judge_version=%s"
                " AND NOT EXISTS (SELECT 1 FROM labels l WHERE l.project_id=t.project_id AND l.judge=t.judge"
                "   AND l.judge_version=t.judge_version AND l.item_key=t.item_key AND l.source='human')"
                " ORDER BY md5(t.item_key) LIMIT 1",  # fixed pseudo-random order, so the list is not sorted by judge verdict
                (project, judge, judge_version),
            ).fetchone()
            counts = c.execute(
                "SELECT count(*) AS total, count(*) FILTER (WHERE EXISTS (SELECT 1 FROM labels l WHERE l.project_id=t.project_id"
                " AND l.judge=t.judge AND l.judge_version=t.judge_version AND l.item_key=t.item_key AND l.source='human')) AS done"
                " FROM label_tasks t WHERE t.project_id=%s AND t.judge=%s AND t.judge_version=%s",
                (project, judge, judge_version),
            ).fetchone()
        counts = counts or {"total": 0, "done": 0}
        if row is None:
            return {"item_key": None, "payload": None, **counts}
        return {**row, **counts}

    def answer_label(
        self,
        project: str,
        judge: str,
        judge_version: str,
        item_key: str,
        human_pass: bool,
        labeler: str,
    ) -> bool:
        with self._conn() as c:
            t = c.execute(
                "SELECT judge_pass FROM label_tasks WHERE project_id=%s AND judge=%s AND judge_version=%s AND item_key=%s",
                (project, judge, judge_version, item_key),
            ).fetchone()
        if t is None:
            return False
        self.add_label(
            project, judge, judge_version, item_key, human_pass, t["judge_pass"], "human", labeler
        )
        return True

    def ground_truth_labels(self, project: str, judge: str, judge_version: str) -> None:
        """Turn tasks that carry a known answer into labels of source `ground_truth` (kept apart from people's)."""
        with self._conn() as c:
            c.execute(
                "INSERT INTO labels (project_id, judge, judge_version, item_key, human_pass, judge_pass, source)"
                " SELECT project_id, judge, judge_version, item_key, ground_truth, judge_pass, 'ground_truth'"
                " FROM label_tasks WHERE project_id=%s AND judge=%s AND judge_version=%s AND ground_truth IS NOT NULL"
                " ON CONFLICT DO NOTHING",
                (project, judge, judge_version),
            )


def dumps(x: Any) -> str:
    return json.dumps(x, default=str)
