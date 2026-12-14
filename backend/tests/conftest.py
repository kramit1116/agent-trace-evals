import gzip
import random
import time

import pytest
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from ate.app import create_app, key_hash
from ate.memory_sink import MemorySink

KEY = "test-key-0123456789"


def make_request(n: int = 3, trace: int = 1, *, start_ns: int | None = None, attrs=None):
    """A trace of n spans: span 1 is the root, the others are its children."""
    start = start_ns or time.time_ns() - 10**9
    req = ExportTraceServiceRequest()
    rs = req.resource_spans.add()
    rs.resource.attributes.add(key="service.name").value.string_value = "agent"
    ss = rs.scope_spans.add()
    for i in range(1, n + 1):
        s = ss.spans.add()
        s.trace_id = trace.to_bytes(16, "big")
        s.span_id = i.to_bytes(8, "big")
        if i > 1:
            s.parent_span_id = (1).to_bytes(8, "big")
        s.name = f"span-{i}"
        s.start_time_unix_nano = start + i
        s.end_time_unix_nano = start + i + 1000
        for k, v in (attrs or {}).items():
            s.attributes.add(key=k).value.string_value = v
    return req


@pytest.fixture
def sink():
    return MemorySink()


@pytest.fixture
def client(sink):
    app = create_app(sink, {key_hash(KEY): "p1"}, batch_ms=5)
    with TestClient(app) as c:
        yield c


def post(client, req, *, key=KEY, gz=False, ctype="application/x-protobuf"):
    body = req.SerializeToString()
    headers = {"content-type": ctype}
    if key:
        headers["authorization"] = f"Bearer {key}"
    if gz:
        body = gzip.compress(body)
        headers["content-encoding"] = "gzip"
    return client.post("/v1/traces", content=body, headers=headers)


def shuffled(items, seed=7):
    items = list(items)
    random.Random(seed).shuffle(items)
    return items
