"""ClickHouse sink: ReplacingMergeTree spans, one insert per batch, dedup token per batch."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from typing import Any

import clickhouse_connect

from .decode import SpanRow

SCHEMA = """
CREATE TABLE IF NOT EXISTS spans (
  project_id LowCardinality(String),
  trace_id FixedString(32),
  span_id FixedString(16),
  parent_span_id String,
  name String,
  kind UInt8,
  start_ns UInt64,
  end_ns UInt64,
  start_time DateTime64(9) MATERIALIZED fromUnixTimestamp64Nano(toInt64(start_ns)),
  status_code UInt8,
  status_message String,
  service LowCardinality(String),
  operation LowCardinality(String),
  provider LowCardinality(String),
  request_model LowCardinality(String),
  response_model LowCardinality(String),
  input_tokens Nullable(UInt32),
  output_tokens Nullable(UInt32),
  tool_name String,
  agent_name String,
  attributes String CODEC(ZSTD(3)),
  events String CODEC(ZSTD(3)),
  ingested_at DateTime64(3) DEFAULT now64(3)
) ENGINE = ReplacingMergeTree(ingested_at)
PARTITION BY toYYYYMMDD(start_time)
ORDER BY (project_id, trace_id, span_id)
SETTINGS non_replicated_deduplication_window = 10000
"""

COLUMNS = [
    "project_id", "trace_id", "span_id", "parent_span_id", "name", "kind", "start_ns", "end_ns",
    "status_code", "status_message", "service", "operation", "provider", "request_model",
    "response_model", "input_tokens", "output_tokens", "tool_name", "agent_name", "attributes",
    "events",
]  # fmt: skip


def to_tuple(r: SpanRow) -> list[Any]:
    c = r.columns
    return [
        r.project_id, r.trace_id, r.span_id, r.parent_span_id, r.name, r.kind, r.start_ns, r.end_ns,
        r.status_code, r.status_message, r.service, c.get("operation", ""), c.get("provider", ""),
        c.get("request_model", ""), c.get("response_model", ""), c.get("input_tokens"),
        c.get("output_tokens"), c.get("tool_name", ""), c.get("agent_name", ""),
        json.dumps(r.attributes, default=str), json.dumps(r.events, default=str),
    ]  # fmt: skip


class ClickHouseSink:
    def __init__(
        self, url: str, user: str = "default", password: str = "", database: str = "default"
    ):
        from urllib.parse import urlparse

        u = urlparse(url)
        if database != "default":
            admin = clickhouse_connect.get_client(
                host=u.hostname or "localhost",
                port=u.port or 8123,
                username=user,
                password=password,
            )
            admin.command(f"CREATE DATABASE IF NOT EXISTS `{database.replace('`', '')}`")
            admin.close()
        self.client = clickhouse_connect.get_client(
            host=u.hostname or "localhost",
            port=u.port or 8123,
            username=user,
            password=password,
            database=database,
        )

    def create_schema(self) -> None:
        self.client.command(SCHEMA)

    async def write(self, rows: Sequence[SpanRow], token: str) -> None:
        data = [to_tuple(r) for r in rows]
        await asyncio.to_thread(
            self.client.insert,
            "spans",
            data,
            column_names=COLUMNS,
            settings={"insert_deduplication_token": token, "async_insert": 0},
        )
