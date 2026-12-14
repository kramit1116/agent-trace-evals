"""Both SDKs send the same scenario to a real HTTP receiver; the stored span shapes must match."""

import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from ate.app import create_app, key_hash
from ate.memory_sink import MemorySink

ROOT = Path(__file__).resolve().parents[2]
KEY = "contract-key-0123456789"
needs = pytest.mark.skipif(
    not shutil.which("node")
    or not (ROOT / "sdk/typescript/dist/index.js").exists()
    or not shutil.which("uv"),
    reason="needs node, uv and `npm run build` in sdk/typescript",
)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def receiver():
    sink = MemorySink()
    port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(create_app(sink, {key_hash(KEY): "p"}), port=port, log_level="error")
    )
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", sink
    server.should_exit = True
    t.join(5)


def shape(sink: MemorySink) -> list[tuple[object, ...]]:
    rows = list(sink.distinct().values())
    by_id = {r.span_id: r for r in rows}
    out = []
    for r in rows:
        parent = by_id[r.parent_span_id].name if r.parent_span_id else None
        c = r.columns
        out.append((r.name, parent, r.service, c.get("operation"), c.get("provider"), c.get("request_model"),
                    c.get("input_tokens"), c.get("output_tokens"), c.get("tool_name"), c.get("agent_name"),
                    r.status_code))  # fmt: skip
    return sorted(out, key=str)


@needs
def test_python_and_typescript_sdks_produce_the_same_spans(receiver):
    url, sink = receiver
    subprocess.run(
        ["uv", "run", "--project", str(ROOT / "sdk/python"), "python", str(ROOT / "sdk/contract/scenario.py"), url, KEY],
        check=True, timeout=120,
    )  # fmt: skip
    py = shape(sink)
    sink.parts.clear()
    sink.tokens.clear()
    subprocess.run(
        ["node", str(ROOT / "sdk/contract/scenario.mjs"), url, KEY], check=True, timeout=60
    )
    ts = shape(sink)
    assert len(py) == 3
    assert py == ts
    assert (
        "invoke_agent auditor",
        None,
        "contract",
        "invoke_agent",
        None,
        None,
        None,
        None,
        None,
        "auditor",
        0,
    ) in py
    assert any(
        r[0] == "chat claude-sonnet-5-5" and r[6:8] == (10, 3) and r[1] == "invoke_agent auditor"
        for r in py
    )
