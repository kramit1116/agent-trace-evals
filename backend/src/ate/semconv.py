"""Mapping from OpenTelemetry GenAI attributes to typed columns.

The GenAI conventions are in Development status and names have changed between releases, so the
current name and the older names we still accept live in this one file. Following a rename is a
change to the table below.
"""

from __future__ import annotations

from typing import Any

# Checked 2026-12-14: every name below exists in opentelemetry-semantic-conventions 0.67b1 (schema 1.45.0), see
# tests/test_semconv.py. The GenAI conventions are still in Development status.
SEMCONV_VERSION = "1.45.0"

# column -> attribute names, newest first
GENAI_COLUMNS: dict[str, tuple[str, ...]] = {
    "operation": ("gen_ai.operation.name",),
    "provider": ("gen_ai.provider.name", "gen_ai.system"),
    "request_model": ("gen_ai.request.model",),
    "response_model": ("gen_ai.response.model",),
    "input_tokens": ("gen_ai.usage.input_tokens", "gen_ai.usage.prompt_tokens"),
    "output_tokens": ("gen_ai.usage.output_tokens", "gen_ai.usage.completion_tokens"),
    "tool_name": ("gen_ai.tool.name",),
    "agent_name": ("gen_ai.agent.name",),
}
INT_COLUMNS = {"input_tokens", "output_tokens"}


def map_genai(attrs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (typed columns, remaining attributes). Attributes that were mapped are not repeated."""
    columns: dict[str, Any] = {}
    used: set[str] = set()
    for column, names in GENAI_COLUMNS.items():
        for name in names:
            if name in attrs:
                used.add(name)
                if column in columns:
                    continue
                value = attrs[name]
                if column in INT_COLUMNS:
                    try:
                        value = int(value)
                    except (TypeError, ValueError):
                        continue
                    if value < 0:
                        continue
                else:
                    value = str(value)
                columns[column] = value
    rest = {k: v for k, v in attrs.items() if k not in used}
    return columns, rest
