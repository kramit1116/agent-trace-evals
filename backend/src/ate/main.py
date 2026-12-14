"""Process entry points. Configuration comes from the environment.

uvicorn ate.main:app      ingest (OTLP receiver), port 4318
uvicorn ate.main:api_app  query and evaluation API, port 8080
"""

from __future__ import annotations

import logging
import os

import structlog
from fastapi import FastAPI

from .api import create_api
from .app import create_app, key_hash
from .clickhouse_sink import ClickHouseSink
from .query import ClickHouseReader
from .store import Store

structlog.configure(
    processors=[
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
)


def _sink() -> ClickHouseSink:
    return ClickHouseSink(
        os.environ["CLICKHOUSE_URL"],
        password=os.environ.get("CLICKHOUSE_PASSWORD", ""),
        database=os.environ.get("CLICKHOUSE_DATABASE", "default"),
    )


def _env_keys(var: str) -> dict[str, str]:
    """VAR="project:key,project2:key2". Only the hash is kept in memory."""
    pairs = [p.split(":", 1) for p in os.environ.get(var, "").split(",") if ":" in p]
    return {key_hash(k): proj for proj, k in pairs}


def _store() -> Store | None:
    dsn = os.environ.get("POSTGRES_DSN")
    if not dsn:
        return None
    store = Store(dsn)
    store.migrate()
    return store


def build_ingest() -> FastAPI:
    sink = _sink()
    sink.create_schema()
    store = _store()
    return create_app(
        sink, _env_keys("INGEST_KEYS"), key_loader=(lambda: store.keys("ingest")) if store else None
    )


def build_api() -> FastAPI:
    sink = _sink()
    sink.create_schema()  # whichever service starts first creates the table
    store = _store()
    if store:  # keys from the environment become real keys, so a restart changes nothing
        for hashed, proj in _env_keys("API_KEYS").items():
            store.create_project(proj)
            store.add_key_hash(proj, hashed, "api", "from environment")
        for hashed, proj in _env_keys("INGEST_KEYS").items():
            store.create_project(proj)
            store.add_key_hash(proj, hashed, "ingest", "from environment")
    return create_api(ClickHouseReader(sink.client), _env_keys("API_KEYS"), store)


app: FastAPI | None = (
    build_ingest()
    if os.environ.get("CLICKHOUSE_URL") and os.environ.get("ATE_ROLE", "ingest") == "ingest"
    else None
)
api_app: FastAPI | None = (
    build_api()
    if os.environ.get("CLICKHOUSE_URL") and os.environ.get("ATE_ROLE") == "api"
    else None
)
