"""Ingest load test over HTTP and query latency of the API (milestone 9).

usage (from backend/): uv run python ../bench/load_test.py --seconds 30 --clients 8 --out ../results/load-DATE.json
env: CLICKHOUSE_URL, CLICKHOUSE_PASSWORD. Starts its own ingest and API processes; uses database `ate_load`.
Ingest: each client posts 200-span protobuf batches as fast as it can. Counts spans acknowledged (HTTP 200),
refused (503), and the time to acknowledgement. Afterwards compares acknowledged with stored spans.
Query: after the load, times the trace list, a trace and the cost view against the spans just written.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime

import httpx
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from ate.clickhouse_sink import ClickHouseSink

KEY, API_KEY = "load-ingest-key", "load-api-key"


def batch(client_id: int, seq: int, size: int = 200) -> bytes:
    req = ExportTraceServiceRequest()
    ss = req.resource_spans.add().scope_spans.add()
    start = time.time_ns() - 10**9
    tid = (((client_id + 1) << 40) + seq).to_bytes(16, "big")  # never all zeros, which is invalid
    for i in range(size):
        s = ss.spans.add()
        s.trace_id = tid
        s.span_id = (i + 1).to_bytes(8, "big")
        if i:
            s.parent_span_id = (1).to_bytes(8, "big")
        s.name = "chat m" if i % 2 else "invoke_agent a"
        s.start_time_unix_nano = start + i * 1000
        s.end_time_unix_nano = start + i * 1000 + 5 * 10**6
        for k, v in (
            ("gen_ai.operation.name", "chat"),
            ("gen_ai.request.model", "claude-sonnet-5-5"),
        ):
            s.attributes.add(key=k).value.string_value = v
        s.attributes.add(key="gen_ai.usage.input_tokens").value.int_value = 500
        s.attributes.add(key="gen_ai.usage.output_tokens").value.int_value = 50
    return req.SerializeToString()


def spawn(module: str, port: int, env: dict[str, str]) -> subprocess.Popen[bytes]:
    p = subprocess.Popen([sys.executable, "-m", "uvicorn", module, "--port", str(port), "--log-level", "error"],
                         env={**os.environ, **env})  # fmt: skip
    for _ in range(100):
        try:
            if httpx.get(f"http://127.0.0.1:{port}/healthz").status_code == 200:
                return p
        except httpx.HTTPError:
            time.sleep(0.2)
    raise RuntimeError("server did not start")


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(p * len(xs)))], 2) if xs else 0.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=int, default=30)
    ap.add_argument("--clients", type=int, default=8)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    base_env = {
        "CLICKHOUSE_URL": os.environ.get("CLICKHOUSE_URL", "http://localhost:8123"),
        "CLICKHOUSE_PASSWORD": os.environ.get("CLICKHOUSE_PASSWORD", ""),
        "CLICKHOUSE_DATABASE": "ate_load",
    }
    ch = ClickHouseSink(
        base_env["CLICKHOUSE_URL"], password=base_env["CLICKHOUSE_PASSWORD"], database="ate_load"
    )
    ch.client.command("DROP TABLE IF EXISTS spans")
    ch.create_schema()
    ingest = spawn("ate.main:app", 4390, {**base_env, "INGEST_KEYS": f"load:{KEY}"})
    stats = {"ok": 0, "busy": 0, "other": 0, "spans": 0}
    lat: list[float] = []
    lock = threading.Lock()
    stop = time.monotonic() + a.seconds

    def worker(cid: int) -> None:
        seq = 0
        with httpx.Client(timeout=30) as c:
            while time.monotonic() < stop:
                body = batch(cid, seq)
                seq += 1
                t = time.perf_counter()
                r = c.post("http://127.0.0.1:4390/v1/traces", content=body,
                           headers={"authorization": f"Bearer {KEY}", "content-type": "application/x-protobuf"})  # fmt: skip
                dt = (time.perf_counter() - t) * 1000
                with lock:
                    if r.status_code == 200:
                        stats["ok"] += 1
                        stats["spans"] += 200
                        lat.append(dt)
                    elif r.status_code == 503:
                        stats["busy"] += 1
                    else:
                        stats["other"] += 1

    t0 = time.monotonic()
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(a.clients)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    elapsed = time.monotonic() - t0
    time.sleep(1)
    stored = int(ch.client.command("SELECT count() FROM (SELECT 1 FROM spans FINAL)"))
    ingest.terminate()
    ingest.wait(10)

    api = spawn(
        "ate.main:api_app", 4391, {**base_env, "ATE_ROLE": "api", "API_KEYS": f"load:{API_KEY}"}
    )
    h = {"authorization": f"Bearer {API_KEY}"}
    tid = ch.client.query("SELECT toString(trace_id) FROM spans LIMIT 1").result_rows[0][0]

    def timed(path: str, reps: int) -> dict[str, float]:
        ts = []
        with httpx.Client(timeout=60) as c:
            c.get(f"http://127.0.0.1:4391{path}", headers=h).raise_for_status()
            for _ in range(reps):
                t = time.perf_counter()
                c.get(f"http://127.0.0.1:4391{path}", headers=h).raise_for_status()
                ts.append((time.perf_counter() - t) * 1000)
        return {"reps": reps, "p50_ms": round(statistics.median(ts), 1), "p95_ms": pct(ts, 0.95)}

    queries = {
        "trace_list_50": timed("/api/traces?limit=50", 30),
        "trace_list_errors_only": timed("/api/traces?limit=50&status=error", 30),
        "one_trace_200_spans": timed(f"/api/traces/{tid}", 30),
        "cost_by_model": timed("/api/costs", 30),
    }
    api.terminate()
    api.wait(10)
    commit = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    res = {
        "clients": a.clients, "seconds": round(elapsed, 1), "batch_spans": 200,
        "requests_ok": stats["ok"], "requests_503": stats["busy"], "requests_other": stats["other"],
        "spans_acknowledged": stats["spans"], "spans_stored_after": stored,
        "acknowledged_but_missing": stats["spans"] - stored,
        "spans_per_second": round(stats["spans"] / elapsed),
        "ack_latency_ms": {"p50": pct(lat, 0.5), "p95": pct(lat, 0.95), "p99": pct(lat, 0.99)},
        "query_latency": queries, "stored_spans_for_queries": stored,
        "date": datetime.now(UTC).strftime("%Y-%m-%d"), "commit": commit,
        "hardware": f"{os.cpu_count()} vCPU cloud VM (client, ingest and ClickHouse share it), {platform.platform()}",
        "note": "one process of ingest, 8 client threads in one Python process; the client is probably a limit",
    }  # fmt: skip
    json.dump(res, open(a.out, "w"), indent=2)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
