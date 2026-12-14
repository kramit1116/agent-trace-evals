"""Needs a ClickHouse server: set CLICKHOUSE_URL (and CLICKHOUSE_PASSWORD). Skipped otherwise."""

import os
import time

import pytest
from conftest import make_request

from ate.clickhouse_sink import ClickHouseSink
from ate.decode import decode
from ate.redact import RedactionRules

URL = os.environ.get("CLICKHOUSE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="CLICKHOUSE_URL not set")


@pytest.fixture
def sink():
    admin = ClickHouseSink(URL or "", password=os.environ.get("CLICKHOUSE_PASSWORD", ""))
    admin.client.command("CREATE DATABASE IF NOT EXISTS ate_test")
    s = ClickHouseSink(
        URL or "", password=os.environ.get("CLICKHOUSE_PASSWORD", ""), database="ate_test"
    )
    s.client.command("DROP TABLE IF EXISTS spans")
    s.create_schema()
    return s


def rows(trace=1, n=4):
    return decode("p1", make_request(n, trace), RedactionRules(), time.time_ns()).rows


async def test_retry_with_the_same_token_stores_once(sink):
    r = rows()
    await sink.write(r, "tok-1")
    await sink.write(r, "tok-1")  # sender retried the same batch
    assert sink.client.command("SELECT count() FROM spans") == 4


async def test_resend_with_new_token_is_deduplicated_on_read(sink):
    r = rows()
    await sink.write(r, "tok-1")
    await sink.write(r, "tok-2")  # same spans, a different batch
    assert sink.client.command("SELECT count() FROM spans") == 8  # merges have not run yet
    assert (
        sink.client.command(
            "SELECT count() FROM (SELECT span_id FROM spans GROUP BY project_id, trace_id, span_id)"
        )
        == 4
    )
    assert sink.client.command("SELECT count() FROM spans FINAL") == 4


async def test_typed_columns_and_orphans(sink):
    req = make_request(2)
    s = req.resource_spans[0].scope_spans[0].spans[1]
    s.attributes.add(key="gen_ai.usage.input_tokens").value.int_value = 7
    s.attributes.add(key="gen_ai.request.model").value.string_value = "m1"
    r = decode("p1", req, RedactionRules(), time.time_ns()).rows
    await sink.write(r[1:], "t")  # the child only; parent has not arrived
    got = sink.client.query(
        "SELECT input_tokens, request_model, parent_span_id FROM spans"
    ).result_rows
    assert got == [(7, "m1", "0000000000000001")]
