"""Query API for the UI and the CLI. Read-only for spans; datasets and runs are added in later modules."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from . import datasets, gate, judge, query
from .app import key_hash
from .evaluators import Item
from .store import Conflict, Store


class ItemIn(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    input: Any
    reference: Any = None
    metadata: dict[str, Any] = {}
    trace_id: str | None = None


class DatasetIn(BaseModel):
    name: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._-]+$")
    items: list[ItemIn] = Field(min_length=1, max_length=50_000)


class FromTracesIn(BaseModel):
    name: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._-]+$")
    trace_ids: list[str] = Field(min_length=1, max_length=5000)


class ScoreIn(BaseModel):
    value: float = Field(ge=0, le=1)
    passed: bool | None = None
    explanation: str = ""


class RunIn(BaseModel):
    dataset: str
    label: str = ""
    versions: dict[str, str]
    scores: dict[str, dict[str, ScoreIn]]


class LabelTaskIn(BaseModel):
    item_key: str
    payload: dict[str, Any]
    judge_pass: bool
    ground_truth: bool | None = None


class LabelAnswerIn(BaseModel):
    judge: str
    judge_version: str
    item_key: str
    human_pass: bool
    labeler: str = ""


def create_api(
    reader: query.Reader, keys: dict[str, str] | None = None, store: Store | None = None
) -> FastAPI:
    """`keys` maps the SHA-256 of an API key to its project id. With a `store`, the keys of the database count too."""
    app = FastAPI(title="agent-trace-evals api")

    def project(authorization: str = Header(default="")) -> str:
        token = authorization[7:] if authorization.lower().startswith("bearer ") else ""
        h = key_hash(token) if token else ""
        proj = (keys or {}).get(h) if token else None
        if proj is None and token and store is not None:
            proj = store.keys("api").get(h)
        if proj is None:
            raise HTTPException(401, "invalid key")
        return proj

    router = APIRouter(prefix="/api")

    @router.get("/traces")
    def traces(
        proj: str = Depends(project),
        since_hours: float = Query(24 * 14, gt=0, le=24 * 365),
        status: str | None = Query(None, pattern="^(ok|error)$"),
        model: str | None = None,
        name: str | None = None,
        attr_key: str | None = None,
        attr_value: str | None = None,
        text: str | None = Query(None, min_length=2, max_length=200),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0, le=100_000),
        now_ns: int | None = None,
    ) -> dict[str, Any]:
        now = now_ns or time.time_ns()
        rows = query.list_traces(
            reader, proj, since_ns=max(0, now - int(since_hours * 3600e9)), until_ns=now + 86400 * 10**9,
            status=status, model=model, name=name, attr_key=attr_key, attr_value=attr_value,
            text=text, limit=limit, offset=offset,
        )  # fmt: skip
        return {"traces": rows, "limit": limit, "offset": offset}

    @router.get("/traces/{trace_id}")
    def trace(trace_id: str, proj: str = Depends(project)) -> dict[str, Any]:
        if len(trace_id) != 32 or any(c not in "0123456789abcdef" for c in trace_id):
            raise HTTPException(400, "trace id must be 32 lowercase hex characters")
        t = query.get_trace(reader, proj, trace_id)
        if t is None:
            raise HTTPException(404, "no such trace")
        return t

    @router.get("/costs")
    def costs(
        proj: str = Depends(project), since_hours: float = Query(24 * 14, gt=0)
    ) -> dict[str, Any]:
        since = max(0, time.time_ns() - int(since_hours * 3600e9))
        return {"rows": query.cost_by_model(reader, proj, since)}

    def need_store() -> Store:
        if store is None:
            raise HTTPException(503, "no database configured")
        return store

    @router.post("/datasets")
    def add_dataset(body: DatasetIn, proj: str = Depends(project)) -> dict[str, Any]:
        try:
            ds = datasets.make(
                body.name, [Item(i.id, i.input, i.reference, i.metadata) for i in body.items]
            )
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        ref = need_store().save_dataset(
            proj, ds, {i.id: i.trace_id for i in body.items if i.trace_id}
        )
        return {"dataset": ref, "items": len(ds.items)}

    @router.post("/datasets/from-traces")
    def dataset_from_traces(body: FromTracesIn, proj: str = Depends(project)) -> dict[str, Any]:
        """Build items from stored traces: the input is what the first model call received (if content was
        kept), else the root span's name. The reference is left empty for a person or a script to fill in."""
        items = []
        for tid in body.trace_ids:
            t = query.get_trace(reader, proj, tid)
            if t is None:
                raise HTTPException(404, f"no such trace {tid}")
            spans: list[dict[str, Any]] = []

            def walk(nodes: list[dict[str, Any]], out: list[dict[str, Any]] = spans) -> None:
                for n in nodes:
                    out.append(n)
                    walk(n["children"], out)

            walk(t["roots"])
            chat = next(
                (
                    s
                    for s in spans
                    if s["operation"] == "chat" and "gen_ai.input.messages" in s["attributes"]
                ),
                None,
            )
            inp = chat["attributes"]["gen_ai.input.messages"] if chat else t["roots"][0]["name"]
            items.append(Item(tid, inp, None, {"source": "trace"}))
        ds = datasets.make(body.name, items)
        ref = need_store().save_dataset(proj, ds, {i.id: i.id for i in items})
        return {"dataset": ref, "items": len(items)}

    @router.get("/datasets")
    def list_datasets(proj: str = Depends(project)) -> dict[str, Any]:
        return {"datasets": need_store().list_datasets(proj)}

    @router.post("/runs")
    def add_run(body: RunIn, proj: str = Depends(project)) -> dict[str, Any]:
        try:
            run_id = need_store().save_run(
                proj, body.dataset, body.versions,
                {m: {i: s.model_dump() for i, s in items.items()} for m, items in body.scores.items()}, body.label,
            )  # fmt: skip
        except Conflict as e:
            raise HTTPException(409, str(e)) from e
        return {"run": run_id}

    @router.get("/runs")
    def list_runs(proj: str = Depends(project)) -> dict[str, Any]:
        return {"runs": need_store().list_runs(proj)}

    @router.get("/runs/{run_id}")
    def get_run(run_id: int, proj: str = Depends(project)) -> dict[str, Any]:
        r = need_store().get_run(proj, run_id)
        if r is None:
            raise HTTPException(404, "no such run")
        return r

    @router.get("/compare")
    def compare(
        base: int, cand: int, proj: str = Depends(project), metric: Annotated[list[str] | None, Query()] = None,
        margin: Annotated[float, Query(ge=0, le=1)] = 0.02, alpha: Annotated[float, Query(gt=0, lt=1)] = 0.05, strict: bool = False,
    ) -> dict[str, Any]:  # fmt: skip
        a, b = need_store().get_run(proj, base), need_store().get_run(proj, cand)
        if a is None or b is None:
            raise HTTPException(404, "no such run")
        try:
            report = gate.compare(a, b, metrics=metric, margin=margin, alpha=alpha, strict=strict)
        except gate.GateRefused as e:
            raise HTTPException(409, str(e)) from e
        # the items that got worse come first, each linking to both runs' scores
        worse = []
        for m in report["metrics"]:
            for item, v in a["scores"][m["metric"]].items():
                c = b["scores"][m["metric"]].get(item)
                if c is not None and c < v:
                    worse.append({"metric": m["metric"], "item": item, "baseline": v, "candidate": c,
                                  "baseline_detail": a["details"][m["metric"]][item], "candidate_detail": b["details"][m["metric"]][item]})  # fmt: skip
        worse.sort(key=lambda w: w["candidate"] - w["baseline"])
        return {**report, "worse_items": worse[:200], "base": base, "cand": cand}

    @router.post("/labels/tasks")
    def add_tasks(
        judge_name: str, judge_version: str, tasks: list[LabelTaskIn], proj: str = Depends(project)
    ) -> dict[str, Any]:
        n = need_store().add_label_tasks(
            proj, judge_name, judge_version, [t.model_dump() for t in tasks]
        )
        return {"added": n}

    @router.get("/labels/next")
    def next_task(
        judge_name: str, judge_version: str, proj: str = Depends(project)
    ) -> dict[str, Any]:
        t = need_store().next_label_task(proj, judge_name, judge_version)
        return t or {"item_key": None, "total": 0, "done": 0}

    @router.post("/labels")
    def answer(body: LabelAnswerIn, proj: str = Depends(project)) -> dict[str, Any]:
        if not need_store().answer_label(
            proj, body.judge, body.judge_version, body.item_key, body.human_pass, body.labeler
        ):
            raise HTTPException(404, "no such task")
        return {"ok": True}

    @router.get("/judges/agreement")
    def agreement(
        judge_name: str,
        judge_version: str,
        source: str = Query("human", pattern="^(human|ground_truth)$"),
        proj: str = Depends(project),
    ) -> dict[str, Any]:
        st = need_store()
        if source == "ground_truth":
            st.ground_truth_labels(proj, judge_name, judge_version)
        rows = st.labels(proj, judge_name, judge_version, source)
        if len(rows) < 2:
            return {
                "source": source,
                "n": len(rows),
                "status": "pending",
                "note": "not enough labels yet",
            }
        res = judge.agreement([r["judge_pass"] for r in rows], [r["human_pass"] for r in rows])
        return {"source": source, "status": "ok", **res}

    app.include_router(router)

    web = Path(__file__).with_name("web")
    app.mount("/ui", StaticFiles(directory=web), name="ui")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(web / "index.html")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        reader.rows("SELECT 1 AS ok", {})
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app
