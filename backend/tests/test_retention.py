import os
import time

import pytest
from test_query import span

from ate.clickhouse_sink import ClickHouseSink
from ate.retention import purge

URL = os.environ.get("CLICKHOUSE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="CLICKHOUSE_URL not set")
DAY = 86400 * 10**9


async def test_old_spans_are_deleted_per_project_and_recent_ones_stay():
    admin = ClickHouseSink(URL or "", password=os.environ.get("CLICKHOUSE_PASSWORD", ""))
    admin.client.command("CREATE DATABASE IF NOT EXISTS ate_test")
    s = ClickHouseSink(
        URL or "", password=os.environ.get("CLICKHOUSE_PASSWORD", ""), database="ate_test"
    )
    s.client.command("DROP TABLE IF EXISTS spans")
    s.create_schema()
    now = time.time_ns()

    def at(trace, days_ago, project):
        sp = span(trace, 1, 0, "x", project=project)
        sp.start_ns, sp.end_ns = now - days_ago * DAY, now - days_ago * DAY + 10
        return sp

    rows = [at(1, 40, "a"), at(2, 10, "a"), at(3, 40, "b"), at(4, 100, "b")]
    await s.write(rows, "ret-1")
    assert purge(s.client, {"a": 30, "b": 365}, now) == {"a": 1, "b": 0}
    left = {
        (r[0], r[1])
        for r in s.client.query("SELECT project_id, toString(trace_id) FROM spans").result_rows
    }
    assert left == {("a", f"{2:032x}"), ("b", f"{3:032x}"), ("b", f"{4:032x}")}
    assert purge(s.client, {"a": 30}, now) == {"a": 0}  # running again changes nothing
    with pytest.raises(ValueError):
        purge(s.client, {"a": 0}, now)
