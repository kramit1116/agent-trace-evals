"""The official OpenTelemetry Python exporter sends to a running ingest. Needs E2E_ENDPOINT, E2E_KEY and CLICKHOUSE_*."""

import os
import time

import pytest

ENDPOINT = os.environ.get("E2E_ENDPOINT")
pytestmark = pytest.mark.skipif(not ENDPOINT, reason="E2E_ENDPOINT not set")


def test_official_exporter_to_clickhouse():
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    from ate.clickhouse_sink import ClickHouseSink

    exporter = OTLPSpanExporter(
        endpoint=f"{ENDPOINT}/v1/traces",
        headers={"Authorization": f"Bearer {os.environ['E2E_KEY']}"},
    )
    provider = TracerProvider(resource=Resource.create({"service.name": "e2e-agent"}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("e2e")
    marker = f"e2e-{time.time_ns()}"
    with tracer.start_as_current_span(marker) as root:
        root.set_attribute("gen_ai.usage.input_tokens", 11)
        with tracer.start_as_current_span("tool-call") as child:
            child.set_attribute("gen_ai.tool.name", "lookup")
    provider.shutdown()  # SimpleSpanProcessor exports synchronously: a 200 means stored
    ch = ClickHouseSink(os.environ["CLICKHOUSE_URL"], password=os.environ["CLICKHOUSE_PASSWORD"])
    n = ch.client.command(
        "SELECT count() FROM spans FINAL WHERE trace_id = (SELECT trace_id FROM spans WHERE name = %(m)s LIMIT 1)",
        parameters={"m": marker},
    )
    assert n == 2
    assert (
        ch.client.command(
            "SELECT tool_name FROM spans WHERE name = 'tool-call' ORDER BY ingested_at DESC LIMIT 1"
        )
        == "lookup"
    )
