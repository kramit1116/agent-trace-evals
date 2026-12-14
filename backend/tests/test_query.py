"""Read side against a real ClickHouse (CLICKHOUSE_URL). Seeds spans directly through the sink."""

import os
import time

import pytest
from fastapi.testclient import TestClient

from ate.api import create_api
from ate.app import key_hash
from ate.clickhouse_sink import ClickHouseSink
from ate.decode import SpanRow
from ate.query import ClickHouseReader, get_trace, list_traces

URL = os.environ.get("CLICKHOUSE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="CLICKHOUSE_URL not set")
NOW = time.time_ns()


def span(trace, sid, parent, name, *, t=0, dur=10**8, status=1, model="", tin=None, tout=None,
         attrs=None, project="p1", op=""):  # fmt: skip
    cols = {"operation": op, "request_model": model, "response_model": model,
            "input_tokens": tin, "output_tokens": tout}  # fmt: skip
    return SpanRow(
        project_id=project, trace_id=f"{trace:032x}", span_id=f"{sid:016x}",
        parent_span_id=f"{parent:016x}" if parent else "", name=name, kind=1,
        start_ns=NOW - 10**10 + t, end_ns=NOW - 10**10 + t + dur, status_code=status,
        status_message="", service="svc", attributes=attrs or {}, columns=cols, events=[],
    )  # fmt: skip


@pytest.fixture(scope="module")
def sink():
    admin = ClickHouseSink(URL or "", password=os.environ.get("CLICKHOUSE_PASSWORD", ""))
    admin.client.command("CREATE DATABASE IF NOT EXISTS ate_test")
    s = ClickHouseSink(
        URL or "", password=os.environ.get("CLICKHOUSE_PASSWORD", ""), database="ate_test"
    )
    s.client.command("DROP TABLE IF EXISTS spans")
    s.create_schema()
    return s


@pytest.fixture(scope="module")
def seeded(sink):
    import asyncio

    rows = [
        # trace 1: agent -> chat (sonnet) -> tool; fine
        span(1, 1, 0, "invoke_agent auditor", op="invoke_agent", dur=3 * 10**9),
        span(
            1,
            2,
            1,
            "chat claude-sonnet-5-5",
            t=10**6,
            model="claude-sonnet-5-5",
            tin=1000,
            tout=100,
            op="chat",
            attrs={"gen_ai.input.messages": "pay vendor ACME 1200", "app.customer": "c7"},
        ),
        span(1, 3, 2, "execute_tool lookup_po", t=2 * 10**6, op="execute_tool"),
        # trace 2: has an error, and an orphan whose parent never arrived
        span(2, 1, 0, "invoke_agent auditor", t=10**9, op="invoke_agent"),
        span(
            2,
            2,
            1,
            "chat qwen3-8b",
            t=10**9 + 1,
            model="qwen3-8b",
            tin=500,
            tout=50,
            op="chat",
            status=2,
            attrs={"app.customer": "c8"},
        ),
        span(2, 3, 99, "late child", t=10**9 + 2),
        # same project name, other project: must never be visible
        span(3, 1, 0, "invoke_agent secret", project="other", op="invoke_agent"),
    ]
    asyncio.run(sink.write(rows, "seed-1"))
    asyncio.run(sink.write(rows[:2], "seed-2"))  # resend of two spans under a new token
    return ClickHouseReader(sink.client)


def test_list_counts_each_span_once_and_orders_newest_first(seeded):
    out = list_traces(seeded, "p1")
    assert [r["trace_id"] for r in out] == [f"{2:032x}", f"{1:032x}"]
    t1 = out[1]
    assert (
        t1["spans"] == 3
        and t1["input_tokens"] == 1000
        and t1["root_name"] == "invoke_agent auditor"
    )
    assert t1["cost_usd"] == pytest.approx((1000 * 3 + 100 * 15) / 1e6)


def test_orphans_errors_and_unknown_cost(seeded):
    t2 = list_traces(seeded, "p1")[0]
    assert t2["orphans"] == 1 and t2["errors"] == 1
    assert t2["cost_usd"] == 0  # qwen3-8b is a local model priced at zero in the bundled file


def test_filters(seeded):
    assert [r["trace_id"] for r in list_traces(seeded, "p1", status="error")] == [f"{2:032x}"]
    assert [r["trace_id"] for r in list_traces(seeded, "p1", model="claude-sonnet-5-5")] == [
        f"{1:032x}"
    ]
    assert len(list_traces(seeded, "p1", attr_key="app.customer", attr_value="c8")) == 1
    assert len(list_traces(seeded, "p1", text="acme")) == 1  # case-insensitive text in messages
    assert list_traces(seeded, "p1", name="no such span") == []


def test_projects_are_isolated(seeded):
    assert get_trace(seeded, "p1", f"{3:032x}") is None
    assert list_traces(seeded, "other")[0]["root_name"] == "invoke_agent secret"


def test_trace_tree_marks_orphans(seeded):
    t = get_trace(seeded, "p1", f"{2:032x}")
    assert t is not None
    roots = {r["name"]: r for r in t["roots"]}
    assert roots["late child"]["orphan"] is True
    assert roots["invoke_agent auditor"]["children"][0]["name"] == "chat qwen3-8b"
    assert t["spans"] == 3 and t["errors"] == 1


def test_http_api(seeded):
    c = TestClient(create_api(seeded, {key_hash("k1"): "p1"}))
    assert c.get("/api/traces").status_code == 401
    h = {"authorization": "Bearer k1"}
    r = c.get("/api/traces", headers=h, params={"status": "error"})
    assert r.status_code == 200 and len(r.json()["traces"]) == 1
    assert (
        c.get(f"/api/traces/{1:032x}", headers=h).json()["roots"][0]["children"][0]["cost_usd"] > 0
    )
    assert c.get("/api/traces/nothex", headers=h).status_code == 400
    assert c.get(f"/api/traces/{9:032x}", headers=h).status_code == 404
    assert c.get("/api/costs", headers=h).json()["rows"][0]["calls"] >= 1
    assert c.get("/api/traces", headers=h, params={"status": "bogus"}).status_code == 422
    assert c.get("/healthz").json() == {"status": "ok"}
