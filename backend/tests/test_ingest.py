import gzip
import time

import pytest
from conftest import KEY, make_request, post, shuffled
from fastapi.testclient import TestClient
from google.protobuf import json_format

from ate.app import create_app, key_hash
from ate.decode import BadRequest, TooLarge, inflate
from ate.memory_sink import MemorySink
from ate.pipeline import Pipeline, QueueFull


def test_stored_and_acknowledged(client, sink):
    r = post(client, make_request(3))
    assert r.status_code == 200
    assert len(sink.distinct()) == 3  # acknowledged means already stored


def spec_json(req) -> str:
    """OTLP/JSON as the official exporters write it: trace and span ids are hex strings, not base64."""
    import base64
    import json

    doc = json_format.MessageToDict(req)
    for rs in doc["resourceSpans"]:
        for ss in rs["scopeSpans"]:
            for sp in ss["spans"]:
                for k in ("traceId", "spanId", "parentSpanId"):
                    if k in sp:
                        sp[k] = base64.b64decode(sp[k]).hex()
    return json.dumps(doc)


def test_json_ids_are_hex_as_the_otlp_spec_says(client, sink):
    r = client.post(
        "/v1/traces",
        content=spec_json(make_request(2, trace=0xABCDEF)),
        headers={"content-type": "application/json", "authorization": f"Bearer {KEY}"},
    )
    assert r.status_code == 200
    assert {k[1] for k in sink.distinct()} == {f"{0xABCDEF:032x}"}
    assert {k[2] for k in sink.distinct()} == {f"{1:016x}", f"{2:016x}"}


def test_json_and_gzip_are_accepted(client, sink):
    req = make_request(2, trace=2)
    r = client.post(
        "/v1/traces",
        content=spec_json(req),
        headers={"content-type": "application/json", "authorization": f"Bearer {KEY}"},
    )
    assert r.status_code == 200
    assert post(client, make_request(2, trace=3), gz=True).status_code == 200
    assert len(sink.distinct()) == 4


def test_bad_key_and_missing_key_are_rejected(client, sink):
    assert post(client, make_request(), key="wrong").status_code == 401
    assert post(client, make_request(), key=None).status_code == 401
    assert not sink.parts


def test_malformed_and_unknown_content_type(client):
    h = {"authorization": f"Bearer {KEY}", "content-type": "application/x-protobuf"}
    assert (
        client.post("/v1/traces", content=b"\xff\xff\xff not proto", headers=h).status_code == 400
    )
    h["content-type"] = "text/plain"
    assert client.post("/v1/traces", content=b"x", headers=h).status_code == 400


def test_partial_success_keeps_good_spans(client, sink):
    req = make_request(3)
    req.resource_spans[0].scope_spans[0].spans[1].end_time_unix_nano = 1  # end before start
    req.resource_spans[0].scope_spans[0].spans[2].span_id = b"\x00" * 8  # zero id
    r = post(client, req)
    assert r.status_code == 200
    assert r.json()["partialSuccess"]["rejectedSpans"] == 2
    assert len(sink.distinct()) == 1


def test_millisecond_timestamps_are_rejected(client, sink):
    r = post(client, make_request(1, start_ns=1_700_000_000_000))  # ms mistaken for ns
    assert r.json()["partialSuccess"]["rejectedSpans"] == 1
    assert not sink.parts


def test_same_batch_twice_and_shuffled_gives_same_result(client, sink):
    reqs = [make_request(5, trace=t) for t in range(1, 6)]
    for r in reqs:
        post(client, r)
    once = {k: (v.name, v.parent_span_id) for k, v in sink.distinct().items()}
    for r in shuffled(reqs + reqs):
        post(client, r)
    twice = {k: (v.name, v.parent_span_id) for k, v in sink.distinct().items()}
    assert once == twice and len(once) == 25


def test_child_before_parent_is_stored_as_sent(client, sink):
    req = make_request(3)
    spans = req.resource_spans[0].scope_spans[0].spans
    only_children = type(req)()
    only_children.resource_spans.add().scope_spans.add().spans.extend(list(spans)[1:])
    assert post(client, only_children).status_code == 200
    rows = list(sink.distinct().values())
    assert all(r.parent_span_id == "0000000000000001" for r in rows)  # parent not stored yet
    assert post(client, req).status_code == 200  # parent arrives late
    assert len(sink.distinct()) == 3


def test_genai_attributes_become_columns(client, sink):
    req = make_request(1)
    s = req.resource_spans[0].scope_spans[0].spans[0]
    s.attributes.add(key="gen_ai.system").value.string_value = "anthropic"  # older name
    s.attributes.add(key="gen_ai.request.model").value.string_value = "m1"
    s.attributes.add(key="gen_ai.usage.prompt_tokens").value.int_value = 12
    s.attributes.add(key="gen_ai.usage.output_tokens").value.int_value = 4
    post(client, req)
    row = next(iter(sink.distinct().values()))
    assert row.columns == {
        "provider": "anthropic",
        "request_model": "m1",
        "input_tokens": 12,
        "output_tokens": 4,
    }
    assert "gen_ai.system" not in row.attributes


def test_planted_secrets_are_not_stored(client, sink):
    secrets = {
        "authorization": "Bearer abcdefghijklmnopqrstuvwxyz",
        "note": "key sk-abcdefghijklmnopqrstuv and mail ravi@example.com card 4111 1111 1111 1111",
        "db_password": "hunter2hunter2",
    }
    post(client, make_request(1, attrs=secrets))
    stored = repr(next(iter(sink.distinct().values())).__dict__)
    for needle in ("abcdefghijklmnopqrstuv", "ravi@example.com", "4111 1111", "hunter2"):
        assert needle not in stored
    assert "[redacted:email]" in stored


def test_card_like_number_failing_luhn_is_kept(client, sink):
    post(client, make_request(1, attrs={"note": "order 1234 5678 9012 3456"}))
    assert "1234 5678 9012 3456" in repr(next(iter(sink.distinct().values())).attributes)


def test_content_can_be_dropped_keeping_length_and_hash():
    from ate.redact import RedactionRules

    out = RedactionRules(keep_content=False).apply({"gen_ai.input.messages": "secret prompt"})
    assert "gen_ai.input.messages" not in out
    assert out["gen_ai.input.messages.length"] == 13


def test_gzip_bomb_and_big_body():
    bomb = gzip.compress(b"\0" * (50 * 1024 * 1024))
    assert len(bomb) < 8 * 1024 * 1024
    with pytest.raises(TooLarge):
        inflate(bomb, "gzip")
    with pytest.raises(TooLarge):
        inflate(b"x" * (9 * 1024 * 1024), None)
    with pytest.raises(BadRequest):
        inflate(b"not gzip", "gzip")


class Slow(MemorySink):
    async def write(self, rows, token):
        import asyncio

        await asyncio.sleep(0.3)
        await super().write(rows, token)


def test_full_queue_answers_503_with_retry_after():
    import threading

    sink = Slow()
    app = create_app(sink, {key_hash(KEY): "p1"}, max_rows=4, batch_ms=1)
    from fastapi.testclient import TestClient

    with TestClient(app) as c:
        results = []
        t = threading.Thread(target=lambda: results.append(post(c, make_request(3, trace=1))))
        t.start()
        time.sleep(0.1)
        r = post(c, make_request(3, trace=2))
        t.join()
    assert r.status_code == 503 and r.headers["retry-after"] == "1"
    assert results[0].status_code == 200
    assert len(sink.distinct()) == 3  # the rejected request stored nothing


class Flaky(MemorySink):
    def __init__(self):
        super().__init__()
        self.calls = 0

    async def write(self, rows, token):
        self.calls += 1
        if self.calls == 1:
            raise OSError("down")
        await super().write(rows, token)


def test_failed_write_is_retried_and_not_acknowledged_early():
    from fastapi.testclient import TestClient

    sink = Flaky()
    with TestClient(create_app(sink, {key_hash(KEY): "p1"}, batch_ms=1)) as c:
        assert post(c, make_request(2)).status_code == 200
    assert sink.calls == 2 and len(sink.distinct()) == 2


def test_storage_down_gives_503_and_nothing_acknowledged():
    from fastapi.testclient import TestClient

    class Down(MemorySink):
        async def write(self, rows, token):
            raise OSError("down")

    with TestClient(create_app(Down(), {key_hash(KEY): "p1"}, batch_ms=1, max_attempts=2)) as c:
        assert post(c, make_request(2)).status_code == 503


def test_health_and_metrics(client):
    assert client.get("/healthz").json()["status"] == "ok"
    post(client, make_request(1))
    assert "ate_spans_total" in client.get("/metrics").text


async def test_pipeline_raises_queue_full():
    p = Pipeline(MemorySink(), max_rows=2)
    from ate.decode import SpanRow

    row = SpanRow("p", "t", "s", "", "n", 0, 1, 2, 0, "", "", {}, {}, [])
    with pytest.raises(QueueFull):
        await p.submit([row, row, row])


def test_database_keys_are_cached_revocable_and_survive_a_database_outage():
    from fastapi.testclient import TestClient

    live = {key_hash("db-key-0123456789"): "p9"}
    state = {"down": False, "calls": 0}

    def loader():
        state["calls"] += 1
        if state["down"]:
            raise ConnectionError("database down")
        return dict(live)

    sink = MemorySink()
    with TestClient(create_app(sink, key_loader=loader, key_ttl_s=0.2)) as c:
        ok = lambda: post(c, make_request(1), key="db-key-0123456789").status_code
        assert ok() == 200 and ok() == 200
        assert state["calls"] == 1  # the second request used the cache
        state["down"] = True
        time.sleep(0.25)
        assert ok() == 200  # reload failed; the last known keys still work
        state["down"] = False
        live.clear()  # key revoked
        time.sleep(0.25)
        assert ok() == 401


def test_secret_keys_are_dropped_at_every_level():
    from ate.redact import RedactionRules

    out = RedactionRules().apply(
        {
            "http.request.header": {"authorization": "Basic dXNlcjpwYXNz", "accept": "json"},
            "tool.args": {
                "db_password": "hunter2",
                "table": "users",
                "nested": [{"x-api-key": "k"}],
            },
        }
    )
    assert out == {
        "http.request.header": {"accept": "json"},
        "tool.args": {"table": "users", "nested": [{}]},
    }


def test_secret_keys_in_an_otlp_kvlist_are_dropped(client, sink):
    req = make_request(1)
    span = req.resource_spans[0].scope_spans[0].spans[0]
    kv = span.attributes.add(key="tool.args").value.kvlist_value
    kv.values.add(key="password").value.string_value = "hunter2"
    kv.values.add(key="query").value.string_value = "select 1"
    post(client, req)
    stored = next(iter(sink.distinct().values())).attributes
    assert "hunter2" not in repr(stored)
    assert "select 1" in repr(stored)


def test_standard_genai_names_survive_redaction():
    from ate.redact import RedactionRules
    from ate.semconv import GENAI_COLUMNS

    names = [n for names in GENAI_COLUMNS.values() for n in names]
    names += [
        "gen_ai.request.max_tokens",
        "gen_ai.request.temperature",
        "gen_ai.usage.input_tokens",
    ]
    out = RedactionRules().apply({n: 1 for n in names})
    assert set(out) == set(names)


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "db_password",
        "X-Api-Key",
        "apiKey",
        "http.cookie",
        "access_token",
        "client.secret",
    ],
)
def test_secret_looking_key_names_are_dropped(key):
    from ate.redact import RedactionRules

    assert RedactionRules().apply({key: "v"}) == {}


def test_oversized_chunked_body_is_refused_without_content_length(client):
    def chunks():
        for _ in range(12):
            yield b"\0" * (1024 * 1024)

    r = client.post(
        "/v1/traces",
        content=chunks(),
        headers={"content-type": "application/x-protobuf", "authorization": f"Bearer {KEY}"},
    )
    assert r.status_code == 413


def test_dedup_tokens_are_random_per_batch_not_counters():
    sink = MemorySink()
    app = create_app(sink, {key_hash(KEY): "p1"}, batch_ms=1)
    with TestClient(app) as c:
        for t in (1, 2, 3):
            assert post(c, make_request(1, trace=t)).status_code == 200
    assert len(sink.tokens) == 3
    assert all(len(t) == 32 and int(t, 16) >= 0 for t in sink.tokens)  # uuid4 hex, no "-1", "-2"


@pytest.mark.parametrize(
    "key",
    [
        "dbpassword",
        "accesstoken",
        "authToken",
        "mysecret",
        "xapikey",
        "refresh_token",
        "DB_PASSWORD",
    ],
)
def test_secret_names_written_as_one_word_are_still_dropped(key):
    from ate.redact import RedactionRules

    assert RedactionRules().apply({key: "v"}) == {}
