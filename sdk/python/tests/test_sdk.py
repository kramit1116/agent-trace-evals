import asyncio

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

import agent_trace_evals as ate
from agent_trace_evals import sdk


@pytest.fixture
def exporter():
    exp = InMemorySpanExporter()
    ate.configure(exporter=exp, service_name="t")
    return exp


def test_agent_tool_and_model_call_form_a_tree_with_genai_attributes(exporter):
    @ate.trace_tool("lookup")
    def lookup(x):
        return x * 2

    @ate.trace_agent("auditor")
    def agent(x):
        with ate.model_call("claude-sonnet-5-5", "anthropic") as call:
            call.record(
                input_tokens=10,
                output_tokens=3,
                input_messages=[{"role": "user", "content": "secret"}],
            )
        return lookup(x)

    assert agent(4) == 8
    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert set(spans) == {"invoke_agent auditor", "chat claude-sonnet-5-5", "execute_tool lookup"}
    root = spans["invoke_agent auditor"]
    assert root.attributes["gen_ai.operation.name"] == "invoke_agent" and root.parent is None
    chat = spans["chat claude-sonnet-5-5"]
    assert chat.parent.span_id == root.context.span_id
    assert chat.attributes["gen_ai.usage.input_tokens"] == 10
    assert chat.attributes["gen_ai.provider.name"] == "anthropic"
    assert "gen_ai.input.messages" not in chat.attributes  # content is opt-in
    assert spans["execute_tool lookup"].attributes["gen_ai.tool.name"] == "lookup"


def test_content_capture_is_opt_in(exporter):
    ate.configure(exporter=exporter, capture_content=True)
    with ate.model_call("m") as call:
        call.record(input_messages=[{"role": "user", "content": "hi"}])
    assert "hi" in exporter.get_finished_spans()[0].attributes["gen_ai.input.messages"]


def test_exceptions_mark_the_span_and_propagate(exporter):
    @ate.trace_tool()
    def boom():
        raise ValueError("bad")

    with pytest.raises(ValueError):
        boom()
    s = exporter.get_finished_spans()[0]
    assert s.status.status_code == StatusCode.ERROR and "ValueError: bad" in s.status.description
    assert s.events[0].name == "exception"


def test_async_agents(exporter):
    @ate.trace_agent("a")
    async def agent():
        await asyncio.sleep(0)
        return 1

    assert asyncio.run(agent()) == 1
    assert exporter.get_finished_spans()[0].name == "invoke_agent a"


def test_run_dataset_links_items_and_survives_a_crash(exporter):
    def fn(x):
        if x == "bad":
            raise RuntimeError("x")
        return x.upper()

    out = ate.run_dataset(
        [{"id": "1", "input": "a"}, {"id": "2", "input": "bad"}, {"id": "3", "input": "c"}], fn
    )
    assert out == {"1": "A", "3": "C"}
    spans = exporter.get_finished_spans()
    assert [s.attributes["ate.item.id"] for s in spans] == ["1", "2", "3"]
    assert spans[1].status.status_code == StatusCode.ERROR


def test_configure_needs_endpoint_and_key():
    with pytest.raises(ValueError):
        ate.configure()
    sdk._provider = None
    with pytest.raises(RuntimeError):
        ate.model_call("m").__enter__()
