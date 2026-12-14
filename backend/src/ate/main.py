"""Process entry point: `uvicorn ate.main:app`. Configuration comes from the environment."""

from __future__ import annotations

import logging
import os

import structlog
from fastapi import FastAPI

from .app import create_app, key_hash
from .clickhouse_sink import ClickHouseSink

structlog.configure(
    processors=[
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
)


def build() -> FastAPI:
    sink = ClickHouseSink(
        os.environ["CLICKHOUSE_URL"],
        password=os.environ.get("CLICKHOUSE_PASSWORD", ""),
    )
    sink.create_schema()
    # INGEST_KEYS="project:key,project2:key2". Only the hash is kept in memory. Postgres-backed keys
    # replace this in a later milestone.
    pairs = [p.split(":", 1) for p in os.environ.get("INGEST_KEYS", "").split(",") if ":" in p]
    return create_app(sink, {key_hash(k): proj for proj, k in pairs})


app: FastAPI | None = build() if os.environ.get("CLICKHOUSE_URL") else None
