"""Decode OTLP/HTTP trace requests into validated span rows."""

from __future__ import annotations

import json
import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from google.protobuf import json_format
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from .redact import RedactionRules
from .semconv import map_genai

MAX_BODY = 8 * 1024 * 1024
# Spans older or newer than this are rejected: they are almost always a unit mistake (ms vs ns).
MIN_NS = int(datetime(2015, 1, 1, tzinfo=UTC).timestamp() * 1e9)
MAX_FUTURE_S = 86400


class BadRequest(Exception):
    pass


class TooLarge(Exception):
    pass


@dataclass
class SpanRow:
    project_id: str
    trace_id: str
    span_id: str
    parent_span_id: str
    name: str
    kind: int
    start_ns: int
    end_ns: int
    status_code: int
    status_message: str
    service: str
    attributes: dict[str, Any]
    columns: dict[str, Any]
    events: list[dict[str, Any]]

    def key(self) -> tuple[str, str, str]:
        return (self.project_id, self.trace_id, self.span_id)


@dataclass
class Decoded:
    rows: list[SpanRow] = field(default_factory=list)
    rejected: int = 0
    reasons: list[str] = field(default_factory=list)


def inflate(body: bytes, encoding: str | None, limit: int = MAX_BODY) -> bytes:
    """Return the body, decompressing gzip while counting output so a bomb cannot fill memory."""
    if len(body) > limit:
        raise TooLarge("body too large")
    if encoding in (None, "", "identity"):
        return body
    if encoding != "gzip":
        raise BadRequest(f"unsupported content-encoding {encoding}")
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(body, limit + 1)
        if d.unconsumed_tail or len(out) > limit:
            raise TooLarge("decompressed body too large")
        out += d.flush()
    except zlib.error as e:
        raise BadRequest("bad gzip") from e
    if len(out) > limit:
        raise TooLarge("decompressed body too large")
    return out


def _any_value(v: Any) -> Any:
    kind = v.WhichOneof("value")
    if kind is None:
        return None
    if kind == "array_value":
        return [_any_value(x) for x in v.array_value.values]
    if kind == "kvlist_value":
        return {kv.key: _any_value(kv.value) for kv in v.kvlist_value.values}
    if kind == "bytes_value":
        return v.bytes_value.hex()
    return getattr(v, kind)


def _attrs(kvs: Any) -> dict[str, Any]:
    return {kv.key: _any_value(kv.value) for kv in kvs}


def _hex_ids_to_base64(doc: Any) -> Any:
    """OTLP/JSON writes trace and span ids as hex strings, while protobuf's JSON mapping expects base64.

    The official exporters follow the OTLP spec (hex), so convert before parsing. Invalid hex is left as it
    is and fails validation later.
    """
    import base64

    def fix(span: dict[str, Any]) -> None:
        for k in ("traceId", "spanId", "parentSpanId"):
            v = span.get(k)
            if isinstance(v, str) and v:
                try:
                    span[k] = base64.b64encode(bytes.fromhex(v)).decode()
                except ValueError:
                    pass
        for link in span.get("links", []) or []:
            if isinstance(link, dict):
                fix(link)

    if isinstance(doc, dict):
        for rs in doc.get("resourceSpans", []) or []:
            for ss in (rs.get("scopeSpans", []) if isinstance(rs, dict) else []) or []:
                for sp in (ss.get("spans", []) if isinstance(ss, dict) else []) or []:
                    if isinstance(sp, dict):
                        fix(sp)
    return doc


def parse_request(body: bytes, content_type: str) -> ExportTraceServiceRequest:
    req = ExportTraceServiceRequest()
    ctype = content_type.split(";")[0].strip().lower()
    try:
        if ctype == "application/x-protobuf":
            req.ParseFromString(body)
        elif ctype == "application/json":
            json_format.ParseDict(
                _hex_ids_to_base64(json.loads(body)), req, ignore_unknown_fields=True
            )
        else:
            raise BadRequest(f"unsupported content type {content_type}")
    except (json_format.ParseError, json.JSONDecodeError, Exception) as e:
        if isinstance(e, BadRequest):
            raise
        raise BadRequest("malformed OTLP payload") from e
    return req


def _validate(trace_id: bytes, span_id: bytes, start: int, end: int, now_ns: int) -> str | None:
    if len(trace_id) != 16 or trace_id == bytes(16):
        return "bad trace id"
    if len(span_id) != 8 or span_id == bytes(8):
        return "bad span id"
    if start < MIN_NS or start > now_ns + MAX_FUTURE_S * 10**9:
        return "start time out of range"
    if end and end < start:
        return "end before start"
    return None


def decode(
    project_id: str, req: ExportTraceServiceRequest, rules: RedactionRules, now_ns: int
) -> Decoded:
    out = Decoded()
    for rs in req.resource_spans:
        res = _attrs(rs.resource.attributes)
        service = str(res.get("service.name", ""))
        for ss in rs.scope_spans:
            for sp in ss.spans:
                err = _validate(
                    sp.trace_id, sp.span_id, sp.start_time_unix_nano, sp.end_time_unix_nano, now_ns
                )
                if err:
                    out.rejected += 1
                    out.reasons.append(err)
                    continue
                attrs = rules.apply(
                    {**{f"resource.{k}": v for k, v in res.items()}, **_attrs(sp.attributes)}
                )
                cols, rest = map_genai(attrs)
                out.rows.append(
                    SpanRow(
                        project_id=project_id,
                        trace_id=sp.trace_id.hex(),
                        span_id=sp.span_id.hex(),
                        parent_span_id=sp.parent_span_id.hex() if sp.parent_span_id else "",
                        name=sp.name[:500],
                        kind=int(sp.kind),
                        start_ns=sp.start_time_unix_nano,
                        end_ns=sp.end_time_unix_nano or sp.start_time_unix_nano,
                        status_code=int(sp.status.code),
                        status_message=rules.scrub_text(sp.status.message)[:1000],
                        service=service,
                        attributes=rest,
                        columns=cols,
                        events=[
                            {
                                "name": e.name,
                                "time_ns": e.time_unix_nano,
                                "attributes": rules.apply(_attrs(e.attributes)),
                            }
                            for e in sp.events
                        ],
                    )
                )
    return out
