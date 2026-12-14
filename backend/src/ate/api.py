"""Query API for the UI and the CLI. Read-only for spans; datasets and runs are added in later modules."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from . import query
from .app import key_hash


def create_api(reader: query.Reader, keys: dict[str, str]) -> FastAPI:
    """`keys` maps the SHA-256 of an API key to its project id (same format as ingest keys)."""
    app = FastAPI(title="agent-trace-evals api")

    def project(authorization: str = Header(default="")) -> str:
        token = authorization[7:] if authorization.lower().startswith("bearer ") else ""
        proj = keys.get(key_hash(token)) if token else None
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

    app.include_router(router)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        reader.rows("SELECT 1 AS ok", {})
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app
