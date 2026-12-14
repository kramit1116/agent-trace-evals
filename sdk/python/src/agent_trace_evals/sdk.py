from __future__ import annotations

import functools
import inspect
import json
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, TypeVar

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.trace import Span, Status, StatusCode

F = TypeVar("F", bound=Callable[..., Any])
_provider: TracerProvider | None = None
_tracer_name = "agent-trace-evals"


def configure(
    endpoint: str | None = None,
    key: str | None = None,
    *,
    service_name: str = "agent",
    exporter: SpanExporter | None = None,
    capture_content: bool = False,
) -> TracerProvider:
    """Send spans to `endpoint` (the base URL of the ingest, e.g. http://localhost:4318).

    `exporter` replaces the network exporter (tests use an in-memory one). Message content is NOT recorded
    unless `capture_content=True`: prompts often hold personal data, so it is opt-in.
    """
    global _provider, _capture
    if exporter is None:
        if not endpoint or not key:
            raise ValueError("endpoint and key are required")
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        exporter = OTLPSpanExporter(
            endpoint=endpoint.rstrip("/") + "/v1/traces", headers={"authorization": f"Bearer {key}"}
        )
        processor: Any = BatchSpanProcessor(exporter)
    else:
        processor = SimpleSpanProcessor(exporter)
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(processor)
    _provider = provider
    _capture = capture_content
    return provider


_capture = False


def _tracer() -> trace.Tracer:
    if _provider is None:
        raise RuntimeError("call configure() first")
    return _provider.get_tracer(_tracer_name)


def flush(timeout_ms: int = 10_000) -> bool:
    return _provider.force_flush(timeout_ms) if _provider else True


def _wrap(
    name: str | None, attrs: Callable[[str], Mapping[str, Any]], prefix: str
) -> Callable[[F], F]:
    def deco(fn: F) -> F:
        label = name or fn.__name__

        def start() -> Any:
            return _tracer().start_as_current_span(
                f"{prefix} {label}", attributes=dict(attrs(label))
            )

        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def awrapper(*a: Any, **k: Any) -> Any:
                with start() as span:
                    return await _guard(span, fn, a, k)

            return awrapper  # type: ignore[return-value]

        @functools.wraps(fn)
        def wrapper(*a: Any, **k: Any) -> Any:
            with start() as span:
                return _guard_sync(span, fn, a, k)

        return wrapper  # type: ignore[return-value]

    return deco


def _fail(span: Span, e: BaseException) -> None:
    span.set_status(Status(StatusCode.ERROR, f"{type(e).__name__}: {e}"[:200]))
    span.record_exception(e)


def _guard_sync(span: Span, fn: Callable[..., Any], a: tuple[Any, ...], k: dict[str, Any]) -> Any:
    try:
        return fn(*a, **k)
    except BaseException as e:
        _fail(span, e)
        raise


async def _guard(span: Span, fn: Callable[..., Any], a: tuple[Any, ...], k: dict[str, Any]) -> Any:
    try:
        return await fn(*a, **k)
    except BaseException as e:
        _fail(span, e)
        raise


def trace_agent(name: str | None = None) -> Callable[[F], F]:
    """Wrap a function as an `invoke_agent` span (sync or async). Exceptions mark the span as an error."""
    return _wrap(
        name,
        lambda n: {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": n},
        "invoke_agent",
    )


def trace_tool(name: str | None = None) -> Callable[[F], F]:
    """Wrap a function as an `execute_tool` span."""
    return _wrap(
        name,
        lambda n: {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": n},
        "execute_tool",
    )


class ModelCall:
    def __init__(self, span: Span):
        self.span = span

    def record(
        self,
        *,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        response_model: str | None = None,
        input_messages: Sequence[Mapping[str, Any]] | None = None,
        output_messages: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        s = self.span
        if input_tokens is not None:
            s.set_attribute("gen_ai.usage.input_tokens", input_tokens)
        if output_tokens is not None:
            s.set_attribute("gen_ai.usage.output_tokens", output_tokens)
        if response_model:
            s.set_attribute("gen_ai.response.model", response_model)
        if _capture and input_messages is not None:
            s.set_attribute("gen_ai.input.messages", json.dumps(input_messages))
        if _capture and output_messages is not None:
            s.set_attribute("gen_ai.output.messages", json.dumps(output_messages))


@contextmanager
def model_call(model: str, provider: str = "unknown") -> Iterator[ModelCall]:
    """`with model_call("claude-sonnet-5-5", "anthropic") as call: ...; call.record(input_tokens=..)`."""
    with _tracer().start_as_current_span(
        f"chat {model}",
        attributes={
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": provider,
            "gen_ai.request.model": model,
        },
    ) as span:
        try:
            yield ModelCall(span)
        except BaseException as e:
            _fail(span, e)
            raise


def run_dataset(
    items: Sequence[Mapping[str, Any]],
    fn: Callable[[Any], Any],
    *,
    id_key: str = "id",
    input_key: str = "input",
) -> dict[str, Any]:
    """Run `fn` on every item's input, one trace per item, and return {item id: output}.

    A crash on one item is recorded as that item's missing output (the evaluator scores it 0), and the
    run continues. Each item runs inside an `invoke_agent` span whose `ate.item.id` attribute links the
    trace to the dataset item.
    """
    outputs: dict[str, Any] = {}
    for item in items:
        iid = str(item[id_key])
        with _tracer().start_as_current_span(
            "invoke_agent run_dataset_item",
            attributes={"gen_ai.operation.name": "invoke_agent", "ate.item.id": iid},
        ) as span:
            try:
                outputs[iid] = fn(item[input_key])
            except Exception as e:  # noqa: BLE001  one bad item must not stop the run
                _fail(span, e)
    return outputs


def upload_run(
    server: str,
    api_key: str,
    dataset: str,
    scores: Mapping[str, Mapping[str, Mapping[str, Any]]],
    *,
    versions: Mapping[str, str],
    label: str = "",
    timeout: float = 30.0,
) -> int:
    """POST scores to `/api/runs` and return the run number.

    `scores` is {metric: {item id: {"value": 0..1, "passed": bool, "explanation": str}}}; `versions` names the
    agent, prompt or model versions the run used. Raises RuntimeError with the server's message on a non-2xx answer
    (a 409 means the dataset version is unknown or the scores do not match its items).
    """
    body = json.dumps(
        {"dataset": dataset, "label": label, "versions": dict(versions), "scores": scores}
    ).encode()
    req = urllib.request.Request(
        server.rstrip("/") + "/api/runs",
        data=body,
        method="POST",
        headers={"content-type": "application/json", "authorization": f"Bearer {api_key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return int(json.load(r)["run"])
    except urllib.error.HTTPError as e:
        raise RuntimeError(
            f"upload failed: HTTP {e.code} {e.read().decode(errors='replace')[:300]}"
        ) from e
