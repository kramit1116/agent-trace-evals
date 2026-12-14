"""Postgres versus ClickHouse for span storage (milestone 3, design section 5).

usage (from backend/):
  uv run --group bench python ../bench/storage_compare.py --db clickhouse --spans 1000000 --out ../results/x.json
  uv run --group bench python ../bench/storage_compare.py --db postgres   --spans 1000000 --out ../results/y.json
env: CLICKHOUSE_URL, CLICKHOUSE_PASSWORD, POSTGRES_DSN

Both databases get the same generated rows in the same order, in batches of 5,000 (what the batch writer
sends). Spans come in traces of 8 to 25 spans (an agent span, then model calls with tool calls) spread over 14 days,
with 300 to 3,000 bytes of message text in the attributes. The data are synthetic, but the shape follows the
GenAI conventions that the ingest maps. Postgres here does NOT enforce uniqueness of (trace, span), which
makes it faster than an idempotent store would be; ClickHouse deduplicates by merge.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import statistics
import subprocess
import time
from datetime import UTC, datetime
from typing import Any

T0 = int(datetime(2026, 11, 1, tzinfo=UTC).timestamp() * 1e9)
DAYS = 14
BATCH = 5000
MODELS = ["claude-sonnet-5-5", "claude-haiku-5-5", "gpt-5.1-mini", "qwen3-8b", "llama-4-scout"]
TOOLS = ["search_vendor", "read_pdf", "lookup_po", "post_ledger", "currency_rate", "ask_human"]
WORDS = ("invoice total vendor purchase order line item tax amount due date currency approve reject "
         "match ledger payment terms net thirty supplier address quantity unit price discount").split()  # fmt: skip


def make_pool(rng: random.Random, n: int = 2000) -> list[str]:
    out = []
    for _ in range(n):
        size = int(min(3000, max(300, rng.lognormvariate(6.6, 0.6))))
        out.append(" ".join(rng.choices(WORDS, k=size // 6))[:size])
    return out


class Generator:
    def __init__(self, total_traces: int, seed: int = 7):
        self.rng = random.Random(seed)
        self.pool = make_pool(self.rng)
        self.total = total_traces
        self.step = DAYS * 86400 * 10**9 // max(total_traces, 1)
        self.trace_ids: list[str] = []  # a sample, for the trace-by-id query

    def trace(self, i: int) -> list[tuple[Any, ...]]:
        r = self.rng
        tid = hashlib.md5(str(i).encode()).hexdigest()
        if i % 500 == 0:
            self.trace_ids.append(tid)
        base = T0 + i * self.step
        customer = f"c{r.randrange(1000)}"
        rows: list[tuple[Any, ...]] = []
        n = 0

        def span(parent: str, name: str, op: str, off: int, dur: int, **kw: Any) -> str:
            nonlocal n
            n += 1
            sid = f"{i * 64 + n:016x}"
            attrs = {"app.customer": customer, "gen_ai.operation.name": op, **kw.pop("attrs", {})}
            err = 2 if r.random() < 0.03 else 1
            rows.append(
                (
                    "demo", tid, sid, parent, name, 3, base + off, base + off + dur, err, "",
                    "invoice-agent", op, "anthropic" if "claude" in kw.get("model", "") else "other",
                    kw.get("model", ""), kw.get("model", ""), kw.get("tin"), kw.get("tout"),
                    kw.get("tool", ""), "auditor" if op == "invoke_agent" else "",
                    json.dumps(attrs), "[]",
                )
            )  # fmt: skip
            return sid

        root = span("", "invoke_agent auditor", "invoke_agent", 0, 10**10)
        off = 10**6
        for _ in range(r.randint(2, 6)):
            model = r.choice(MODELS)
            tin, tout = r.randint(300, 9000), r.randint(20, 1500)
            text = r.choice(self.pool)
            chat = span(
                root, f"chat {model}", "chat", off, r.randint(3 * 10**8, 4 * 10**9),
                model=model, tin=tin, tout=tout,
                attrs={"gen_ai.input.messages": text, "gen_ai.usage.input_tokens": tin},
            )  # fmt: skip
            for _ in range(r.randint(0, 2)):
                tool = r.choice(TOOLS)
                span(chat, f"execute_tool {tool}", "execute_tool", off + 10**6, r.randint(10**6, 10**9),
                     tool=tool, attrs={"gen_ai.tool.name": tool, "gen_ai.tool.call.result": r.choice(self.pool)[:400]})  # fmt: skip
            off += 10**9
        return rows

    def batches(self, spans: int):
        i, buf = 0, []
        while True:
            buf.extend(self.trace(i))
            i += 1
            if len(buf) >= BATCH:
                yield buf[:BATCH]
                buf = buf[BATCH:]
                spans -= BATCH
                if spans <= 0:
                    return


COLS = [
    "project_id", "trace_id", "span_id", "parent_span_id", "name", "kind", "start_ns", "end_ns",
    "status_code", "status_message", "service", "operation", "provider", "request_model",
    "response_model", "input_tokens", "output_tokens", "tool_name", "agent_name", "attributes", "events",
]  # fmt: skip

PG_SCHEMA = """
DROP TABLE IF EXISTS evalitems; DROP TABLE IF EXISTS spans CASCADE;
CREATE TABLE spans (
  project_id text, trace_id text, span_id text, parent_span_id text, name text, kind smallint,
  start_ns bigint, end_ns bigint, start_time timestamptz NOT NULL, status_code smallint, status_message text,
  service text, operation text, provider text, request_model text, response_model text,
  input_tokens int, output_tokens int, tool_name text, agent_name text, attributes jsonb, events jsonb
) PARTITION BY RANGE (start_time);
"""
PG_INDEXES = """
CREATE INDEX ON spans (trace_id);
CREATE INDEX ON spans USING gin (attributes jsonb_path_ops);
"""
CH_DROP = "DROP TABLE IF EXISTS spans; DROP TABLE IF EXISTS evalitems"


def pctl(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))]


def timed(fn, reps: int) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    ts = []
    for k in range(reps):
        t = time.perf_counter()
        fn(k)
        ts.append((time.perf_counter() - t) * 1000)
    return {
        "reps": reps,
        "p50_ms": round(statistics.median(ts), 2),
        "p95_ms": round(pctl(ts, 0.95), 2),
        "max_ms": round(max(ts), 2),
    }


def run_postgres(a: argparse.Namespace, gen: Generator) -> dict[str, Any]:
    import psycopg

    dsn = os.environ["POSTGRES_DSN"]
    con = psycopg.connect(dsn, autocommit=True)
    cur = con.cursor()
    cur.execute(PG_SCHEMA)  # type: ignore[arg-type]
    for d in range(DAYS + 3):
        day = datetime.fromtimestamp(T0 / 1e9 + d * 86400, UTC).strftime("%Y-%m-%d")
        nxt = datetime.fromtimestamp(T0 / 1e9 + (d + 1) * 86400, UTC).strftime("%Y-%m-%d")
        cur.execute(
            f"CREATE TABLE spans_{d} PARTITION OF spans FOR VALUES FROM ('{day}') TO ('{nxt}')"
        )  # type: ignore[arg-type]
    cur.execute(PG_INDEXES)  # type: ignore[arg-type]
    cols = COLS[:7] + ["start_time"] + COLS[8:]
    stmt = f"COPY spans ({', '.join(cols)}) FROM STDIN"
    t_ins = time.perf_counter()
    gen_s = 0.0
    n = 0
    it = gen.batches(a.spans)
    while True:
        g = time.perf_counter()
        b = next(it, None)
        gen_s += time.perf_counter() - g
        if b is None:
            break
        with cur.copy(stmt) as cp:  # type: ignore[arg-type]
            for r in b:
                cp.write_row(r[:7] + (datetime.fromtimestamp(r[6] / 1e9, UTC),) + r[8:])
        n += len(b)
    ins_s = time.perf_counter() - t_ins - gen_s
    cur.execute("VACUUM ANALYZE spans")
    cur.execute(
        "SELECT sum(pg_total_relation_size(c.oid)) FROM pg_class c WHERE c.relname ~ '^spans(_[0-9]+)?(_.*)?$' AND c.relkind IN ('r','i')"
    )
    size = int(cur.fetchone()[0])  # type: ignore[index]
    # eval items for the comparison join: two runs over the same 10,000 traces
    cur.execute("CREATE TABLE evalitems (run_id int, trace_id text, score real)")
    sample = gen.trace_ids[: min(10000, len(gen.trace_ids))]
    with cur.copy("COPY evalitems FROM STDIN") as cp:
        for run in (1, 2):
            for t in sample:
                cp.write_row((run, t, random.random()))
    cur.execute("CREATE INDEX ON evalitems (trace_id)")
    rng = random.Random(3)

    def q(sql: str, params: Any = None) -> Any:
        cur.execute(sql, params)  # type: ignore[arg-type]
        return cur.fetchall()

    queries = {
        "trace_by_id": lambda k: q("SELECT * FROM spans WHERE trace_id=%s ORDER BY start_ns", (rng.choice(gen.trace_ids),)),
        "attribute_search": lambda k: q("SELECT trace_id, span_id FROM spans WHERE attributes @> %s::jsonb ORDER BY start_time DESC LIMIT 50", (json.dumps({"app.customer": f"c{rng.randrange(1000)}"}),)),
        "cost_by_model_per_day": lambda k: q("SELECT date_trunc('day', start_time), response_model, sum(input_tokens), sum(output_tokens), count(*) FROM spans WHERE operation='chat' GROUP BY 1,2"),
        "p95_latency_by_span_name": lambda k: q("SELECT name, percentile_cont(0.95) WITHIN GROUP (ORDER BY end_ns-start_ns), count(*) FROM spans GROUP BY name"),
        "run_comparison_join": lambda k: q("SELECT e.run_id, avg(e.score), sum(s.t) FROM evalitems e JOIN (SELECT trace_id, sum(coalesce(input_tokens,0)+coalesce(output_tokens,0)) t FROM spans WHERE trace_id IN (SELECT trace_id FROM evalitems) GROUP BY trace_id) s USING (trace_id) GROUP BY e.run_id"),
    }  # fmt: skip
    return {
        "rows": n,
        "insert_seconds": ins_s,
        "bytes": size,
        "queries": run_queries(queries, a.spans),
    }


def run_clickhouse(a: argparse.Namespace, gen: Generator) -> dict[str, Any]:
    import clickhouse_connect

    from ate.clickhouse_sink import SCHEMA, to_tuple  # noqa: F401

    u = os.environ.get("CLICKHOUSE_URL", "http://localhost:8123").split("//")[1].split(":")
    cl = clickhouse_connect.get_client(
        host=u[0], port=int(u[1]), password=os.environ.get("CLICKHOUSE_PASSWORD", "")
    )
    for s in CH_DROP.split(";"):
        cl.command(s)
    cl.command(SCHEMA)
    t_ins = time.perf_counter()
    gen_s = 0.0
    n = 0
    it = gen.batches(a.spans)
    while True:
        g = time.perf_counter()
        b = next(it, None)
        gen_s += time.perf_counter() - g
        if b is None:
            break
        cl.insert("spans", [list(r) for r in b], column_names=COLS, settings={"async_insert": 0})
        n += len(b)
    ins_s = time.perf_counter() - t_ins - gen_s
    cl.command("OPTIMIZE TABLE spans FINAL")
    size = int(
        cl.query(
            "SELECT sum(bytes_on_disk) FROM system.parts WHERE table='spans' AND active"
        ).result_rows[0][0]
    )
    cl.command(
        "CREATE TABLE evalitems (run_id Int32, trace_id String, score Float32) ENGINE=MergeTree ORDER BY trace_id"
    )
    sample = gen.trace_ids[: min(10000, len(gen.trace_ids))]
    cl.insert(
        "evalitems",
        [[run, t, random.random()] for run in (1, 2) for t in sample],
        column_names=["run_id", "trace_id", "score"],
    )
    rng = random.Random(3)

    def q(sql: str, params: Any = None) -> Any:
        return cl.query(sql, parameters=params).result_rows

    queries = {
        "trace_by_id": lambda k: q("SELECT * FROM spans FINAL WHERE trace_id={t:String} ORDER BY start_ns", {"t": rng.choice(gen.trace_ids)}),
        "attribute_search": lambda k: q("SELECT trace_id, span_id FROM spans FINAL WHERE attributes LIKE {p:String} ORDER BY start_time DESC LIMIT 50", {"p": f'%"app.customer": "c{rng.randrange(1000)}"%'}),
        "cost_by_model_per_day": lambda k: q("SELECT toStartOfDay(start_time), response_model, sum(input_tokens), sum(output_tokens), count() FROM spans FINAL WHERE operation='chat' GROUP BY 1,2"),
        "p95_latency_by_span_name": lambda k: q("SELECT name, quantile(0.95)(end_ns-start_ns), count() FROM spans FINAL GROUP BY name"),
        "run_comparison_join": lambda k: q("SELECT e.run_id, avg(e.score), sum(s.t) FROM evalitems e JOIN (SELECT trace_id, sum(coalesce(input_tokens,0)+coalesce(output_tokens,0)) t FROM spans FINAL WHERE trace_id IN (SELECT trace_id FROM evalitems) GROUP BY trace_id) s USING (trace_id) GROUP BY e.run_id"),
    }  # fmt: skip
    return {
        "rows": n,
        "insert_seconds": ins_s,
        "bytes": size,
        "queries": run_queries(queries, a.spans),
    }


def run_queries(queries: dict[str, Any], spans: int) -> dict[str, Any]:
    out = {}
    for name, fn in queries.items():
        reps = 100 if name in ("trace_by_id", "attribute_search") else 7
        fn(0)  # warm up
        out[name] = timed(fn, reps)
        print(name, out[name], flush=True)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", choices=["postgres", "clickhouse"], required=True)
    ap.add_argument("--spans", type=int, default=1_000_000)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    gen = Generator(total_traces=a.spans // 9)
    res = (run_postgres if a.db == "postgres" else run_clickhouse)(a, gen)
    res["spans_per_second_insert"] = round(res["rows"] / res["insert_seconds"])
    res["bytes_per_span"] = round(res["bytes"] / res["rows"], 1)
    res["insert_seconds"] = round(res["insert_seconds"], 1)
    commit = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    res.update(
        db=a.db, target_spans=a.spans, date=datetime.now(UTC).strftime("%Y-%m-%d"), commit=commit,
        hardware=f"{os.cpu_count()} vCPU cloud VM, {platform.platform()}", python=platform.python_version(),
    )  # fmt: skip
    with open(a.out, "w") as f:
        json.dump(res, f, indent=2)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
