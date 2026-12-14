"""Read side: trace list, search, trace tree and cost, over the ClickHouse `spans` table.

Spans are read with FINAL so that a duplicate row that has not merged yet is never counted twice.
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from . import pricing


class Reader(Protocol):
    def rows(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]: ...


class ClickHouseReader:
    def __init__(self, client: Any):
        self.client = client

    def rows(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        res = self.client.query(sql, parameters=params)
        # FixedString columns (trace and span ids) arrive as bytes
        return [
            {
                k: v.decode() if isinstance(v, bytes) else v
                for k, v in zip(res.column_names, r, strict=True)
            }
            for r in res.result_rows
        ]


def _span_cost(r: dict[str, Any]) -> float | None:
    return pricing.cost(
        r["response_model"] or r["request_model"], r["input_tokens"], r["output_tokens"]
    )


def list_traces(
    rd: Reader,
    project: str,
    *,
    since_ns: int = 0,
    until_ns: int = 2**63,
    status: str | None = None,
    model: str | None = None,
    name: str | None = None,
    attr_key: str | None = None,
    attr_value: str | None = None,
    text: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Traces, newest first. Filters match any span of the trace (status=error means some span failed)."""
    where = ["project_id={p:String}", "start_ns>={since:UInt64}", "start_ns<{until:UInt64}"]
    params: dict[str, Any] = {"p": project, "since": since_ns, "until": until_ns}
    having = []
    if model:
        having.append("countIf(request_model={m:String} OR response_model={m:String})>0")
        params["m"] = model
    if name:
        having.append("countIf(positionCaseInsensitive(name,{n:String})>0)>0")
        params["n"] = name
    if status == "error":
        having.append("countIf(status_code=2)>0")
    elif status == "ok":
        having.append("countIf(status_code=2)=0")
    if attr_key and attr_value is not None:
        having.append("countIf(JSONExtractString(attributes,{ak:String})={av:String})>0")
        params.update(ak=attr_key, av=attr_value)
    if text:
        having.append("countIf(positionCaseInsensitive(attributes,{t:String})>0)>0")
        params["t"] = text
    # Inner aliases carry a t_ prefix: an alias equal to a column name (start_ns, input_tokens) would be
    # substituted into the WHERE clause by ClickHouse.
    sql = f"""
      SELECT trace_id, t_start AS start_ns, t_dur AS duration_ns, t_spans AS spans, t_errors AS errors,
             t_in AS input_tokens, t_out AS output_tokens, t_root AS root_name, t_orphans AS orphans
      FROM (
        SELECT trace_id, min(start_ns) AS t_start, max(end_ns)-min(start_ns) AS t_dur,
               count() AS t_spans, countIf(status_code=2) AS t_errors,
               sum(coalesce(input_tokens,0)) AS t_in, sum(coalesce(output_tokens,0)) AS t_out,
               argMinIf(name, start_ns, parent_span_id='') AS t_root,
               arrayCount(p -> p != '' AND NOT has(t_ids, p), t_parents) AS t_orphans,
               groupArray(span_id) AS t_ids, groupArray(parent_span_id) AS t_parents
        FROM spans FINAL
        WHERE {" AND ".join(where)}
        GROUP BY trace_id
        {"HAVING " + " AND ".join(having) if having else ""}
        ORDER BY t_start DESC
        LIMIT {int(limit)} OFFSET {int(offset)})
      ORDER BY t_start DESC
    """
    out = rd.rows(sql, params)
    if not out:
        return out
    by_model = rd.rows(
        """SELECT trace_id, if(response_model!='',response_model,request_model) AS model,
                  sum(coalesce(input_tokens,0)) AS i, sum(coalesce(output_tokens,0)) AS o
           FROM spans FINAL WHERE project_id={p:String} AND trace_id IN {ids:Array(String)}
             AND operation='chat' GROUP BY trace_id, model""",
        {"p": project, "ids": [r["trace_id"] for r in out]},
    )
    costs: dict[str, float | None] = {}
    for m in by_model:
        c = pricing.cost(m["model"], m["i"], m["o"])
        prev = costs.get(m["trace_id"], 0.0)
        costs[m["trace_id"]] = None if c is None or prev is None else prev + c
    for r in out:
        r["cost_usd"] = costs.get(r["trace_id"])
    return out


def get_trace(rd: Reader, project: str, trace_id: str) -> dict[str, Any] | None:
    """One trace as a forest. A span whose parent never arrived is returned as a root with orphan=True."""
    rows = rd.rows(
        "SELECT * EXCEPT (start_time) FROM spans FINAL WHERE project_id={p:String} AND trace_id={t:String}"
        " ORDER BY start_ns, span_id",
        {"p": project, "t": trace_id},
    )
    if not rows:
        return None
    ids = {r["span_id"] for r in rows}
    nodes: dict[str, dict[str, Any]] = {}
    for r in rows:
        r["attributes"] = json.loads(r["attributes"] or "{}")
        r["events"] = json.loads(r["events"] or "[]")
        r["cost_usd"] = _span_cost(r)
        r["orphan"] = bool(r["parent_span_id"]) and r["parent_span_id"] not in ids
        r["children"] = []
        nodes[r["span_id"]] = r
    roots = []
    for r in rows:
        if r["parent_span_id"] in nodes:
            nodes[r["parent_span_id"]]["children"].append(r)
        else:
            roots.append(r)
    start = min(r["start_ns"] for r in rows)
    end = max(r["end_ns"] for r in rows)
    costs = [r["cost_usd"] for r in rows if r["cost_usd"] is not None]
    return {
        "trace_id": trace_id,
        "start_ns": start,
        "duration_ns": end - start,
        "spans": len(rows),
        "errors": sum(1 for r in rows if r["status_code"] == 2),
        "input_tokens": sum(r["input_tokens"] or 0 for r in rows),
        "output_tokens": sum(r["output_tokens"] or 0 for r in rows),
        "cost_usd": sum(costs) if costs else None,
        "roots": roots,
    }


def cost_by_model(rd: Reader, project: str, since_ns: int = 0) -> list[dict[str, Any]]:
    rows = rd.rows(
        """SELECT toDate(start_time) AS day, if(response_model!='',response_model,request_model) AS model,
                  count() AS calls, sum(coalesce(input_tokens,0)) AS input_tokens,
                  sum(coalesce(output_tokens,0)) AS output_tokens
           FROM spans FINAL WHERE project_id={p:String} AND operation='chat' AND start_ns>={s:UInt64}
           GROUP BY day, model ORDER BY day, model""",
        {"p": project, "s": since_ns},
    )
    for r in rows:
        r["day"] = str(r["day"])
        r["cost_usd"] = pricing.cost(r["model"], r["input_tokens"], r["output_tokens"])
    return rows
