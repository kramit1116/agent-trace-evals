"""HTTP receiver for OTLP traces."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import FastAPI, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

from .decode import BadRequest, TooLarge, decode, inflate, parse_request
from .memory_sink import MemorySink
from .pipeline import Pipeline, QueueFull, Sink, WriteFailed
from .redact import RedactionRules

log = structlog.get_logger()

SPANS = Counter("ate_spans_total", "Spans by outcome", ["outcome"])
REQUESTS = Counter("ate_ingest_requests_total", "Ingest requests by status", ["status"])
ACK = Histogram("ate_ack_seconds", "Time from request to acknowledgement")


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def create_app(
    sink: Sink | None = None,
    keys: dict[str, str] | None = None,
    rules: RedactionRules | None = None,
    key_loader: Callable[[], dict[str, str]] | None = None,
    key_ttl_s: float = 10.0,
    **pipeline_args: Any,
) -> FastAPI:
    """`keys` maps the SHA-256 of an ingest key to its project id."""
    pipeline = Pipeline(sink or MemorySink(), **pipeline_args)
    static_keys = keys or {}
    cache: dict[str, Any] = {"at": -1e9, "keys": {}}

    def lookup(h: str) -> str | None:
        """Static keys first, then the database's keys, cached for `key_ttl_s` seconds (so a revoked key
        stops working within that time). If the database is down, the last known keys stay valid."""
        if h in static_keys:
            return static_keys[h]
        if key_loader is None:
            return None
        if time.monotonic() - cache["at"] > key_ttl_s:
            try:
                cache["keys"] = key_loader()
            except Exception:  # noqa: BLE001  keep serving with the last known keys
                log.warning("key_reload_failed")
            cache["at"] = time.monotonic()
        found: str | None = cache["keys"].get(h)
        return found

    redaction = rules or RedactionRules()

    @asynccontextmanager
    async def lifespan(_: FastAPI):  # type: ignore[no-untyped-def]
        await pipeline.start()
        yield
        await pipeline.stop()

    app = FastAPI(lifespan=lifespan, title="agent-trace-evals ingest")
    app.state.pipeline = pipeline

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"status": "ok", "queued_rows": pipeline.pending_rows}

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    def reply(status: int, body: dict[str, Any], headers: dict[str, str] | None = None) -> Response:
        import json

        REQUESTS.labels(str(status)).inc()
        return Response(
            json.dumps(body), status_code=status, media_type="application/json", headers=headers
        )

    @app.post("/v1/traces")
    async def traces(request: Request) -> Response:
        started = time.monotonic()
        auth = request.headers.get("authorization", "")
        token = auth[7:] if auth.lower().startswith("bearer ") else ""
        project = lookup(key_hash(token)) if token else None
        if project is None:
            return reply(401, {"error": "invalid key"})
        try:
            declared = int(request.headers.get("content-length", "0"))
        except ValueError:
            declared = 0
        if declared > 8 * 1024 * 1024:
            return reply(413, {"error": "body too large"})
        try:
            body_bytes = bytearray()
            async for chunk in request.stream():  # stop reading as soon as the limit is passed
                body_bytes += chunk
                if len(body_bytes) > 8 * 1024 * 1024:
                    raise TooLarge("body too large")
            raw = inflate(bytes(body_bytes), request.headers.get("content-encoding"))
            req = parse_request(raw, request.headers.get("content-type", ""))
        except TooLarge:
            return reply(413, {"error": "body too large"})
        except BadRequest as e:
            return reply(400, {"error": str(e)})
        decoded = decode(project, req, redaction, time.time_ns())
        try:
            await pipeline.submit(decoded.rows)
        except QueueFull:
            SPANS.labels("busy").inc(len(decoded.rows))
            return reply(503, {"error": "busy"}, {"Retry-After": "1"})
        except WriteFailed:
            log.error("write_failed", rows=len(decoded.rows))
            return reply(503, {"error": "storage unavailable"}, {"Retry-After": "5"})
        SPANS.labels("stored").inc(len(decoded.rows))
        SPANS.labels("rejected").inc(decoded.rejected)
        ACK.observe(time.monotonic() - started)
        body: dict[str, Any] = {}
        if decoded.rejected:
            body["partialSuccess"] = {
                "rejectedSpans": decoded.rejected,
                "errorMessage": "; ".join(sorted(set(decoded.reasons))),
            }
        return reply(200, body)

    return app
