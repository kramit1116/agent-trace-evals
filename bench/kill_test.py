"""Kill the ingest process at random moments under load and compare acknowledged spans with stored ones.

usage: python bench/kill_test.py --kills 20 --out results/kill-DATE.json
env:   CLICKHOUSE_URL, CLICKHOUSE_PASSWORD  (a ClickHouse server; the `spans` table is recreated)
Run from backend/ so that `ate` is importable (uv run python ../bench/kill_test.py ...).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import random
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime

import httpx
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from ate.clickhouse_sink import ClickHouseSink

KEY = "kill-test-key"
PORT = 4399
URL = f"http://127.0.0.1:{PORT}/v1/traces"


def batch(seq: int, size: int = 50) -> tuple[bytes, list[str]]:
    req = ExportTraceServiceRequest()
    ss = req.resource_spans.add().scope_spans.add()
    ids = []
    start = time.time_ns() - 10**9
    for i in range(size):
        s = ss.spans.add()
        s.trace_id = (seq + 1).to_bytes(16, "big")
        s.span_id = (i + 1).to_bytes(8, "big")
        s.name = f"b{seq}-{i}"
        s.start_time_unix_nano = start + i
        s.end_time_unix_nano = start + i + 10
        ids.append(f"{seq + 1:032x}:{i + 1:016x}")
    return req.SerializeToString(), ids


def start_server() -> subprocess.Popen[bytes]:
    env = {**os.environ, "INGEST_KEYS": f"kill:{KEY}"}
    p = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "ate.main:app",
            "--port",
            str(PORT),
            "--log-level",
            "error",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(100):
        try:
            if httpx.get(f"http://127.0.0.1:{PORT}/healthz", timeout=0.5).status_code == 200:
                return p
        except httpx.HTTPError:
            time.sleep(0.1)
    raise RuntimeError("server did not start")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kills", type=int, default=20)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    ch = ClickHouseSink(
        os.environ["CLICKHOUSE_URL"], password=os.environ.get("CLICKHOUSE_PASSWORD", "")
    )
    ch.client.command("DROP TABLE IF EXISTS spans")
    ch.create_schema()
    acked: set[str] = set()
    sent_batches = 0
    lock = threading.Lock()
    stop = threading.Event()
    counter = iter(range(10**9))

    def worker() -> None:
        nonlocal sent_batches
        client = httpx.Client(timeout=5)
        while not stop.is_set():
            with lock:
                seq = next(counter)
                sent_batches += 1
            body, ids = batch(seq)
            # A sender retries a batch that was not acknowledged, with the same ids (as OTel exporters do).
            for _ in range(60):
                if stop.is_set():
                    return
                try:
                    r = client.post(
                        URL,
                        content=body,
                        headers={
                            "content-type": "application/x-protobuf",
                            "authorization": f"Bearer {KEY}",
                        },
                    )
                    if r.status_code == 200:
                        with lock:
                            acked.update(ids)
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.05)

    proc = start_server()
    threads = [threading.Thread(target=worker) for _ in range(a.workers)]
    for t in threads:
        t.start()
    rng = random.Random(42)
    kills = 0
    for _ in range(a.kills):
        time.sleep(rng.uniform(0.3, 1.5))
        proc.send_signal(signal.SIGKILL)
        proc.wait()
        kills += 1
        time.sleep(rng.uniform(0.0, 0.3))
        proc = start_server()
    time.sleep(2)
    stop.set()
    for t in threads:
        t.join()
    proc.terminate()
    proc.wait()
    rows = ch.client.query(
        "SELECT concat(trace_id, ':', span_id) FROM spans GROUP BY trace_id, span_id"
    ).result_rows
    stored = {r[0] for r in rows}
    total_rows = ch.client.command("SELECT count() FROM spans")
    lost = sorted(acked - stored)
    result = {
        "date": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "commit": subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], check=False, capture_output=True, text=True
        ).stdout.strip(),
        "machine": f"{platform.processor() or platform.machine()}, {os.cpu_count()} cpus, {platform.platform()}",
        "command": "uv run python ../bench/kill_test.py " + " ".join(sys.argv[1:]),
        "kills": kills,
        "workers": a.workers,
        "batches_started": sent_batches,
        "span_per_batch": 50,
        "acknowledged_spans": len(acked),
        "stored_distinct_spans": len(stored),
        "stored_rows_including_duplicates": total_rows,
        "acknowledged_spans_lost": len(lost),
        "lost_examples": lost[:5],
        "stored_but_never_acknowledged": len(stored - acked),
    }
    with open(a.out, "w") as f:
        json.dump(result, f, indent=1)
    print(json.dumps(result, indent=1))
    sys.exit(1 if lost else 0)


if __name__ == "__main__":
    main()
