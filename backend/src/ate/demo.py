"""Deterministic demo traces for the UI, the browser tests and `docker compose up`.

The traces imitate an invoice-checking agent (one agent span, model calls and tool calls). They are
SYNTHETIC: generated here with a fixed seed, not recorded from any real system. The recorded
invoice-audit-agent fixture is loaded by `ate.dogfood`.
"""

from __future__ import annotations

import random

from .decode import SpanRow

TOOLS = ["read_pdf", "lookup_vendor", "check_gstin", "post_ledger"]
MODELS = [("claude-sonnet-5-5", "anthropic"), ("qwen3-8b", "local")]


class _Trace:
    def __init__(self, project: str, t: int, start: int, rows: list[SpanRow]):
        self.project, self.t, self.start, self.rows, self.n = project, t, start, rows, 0
        self.tid = f"{0xD0000 + t:032x}"

    def add(self, parent: str, name: str, off: int, dur: int, *, op: str, status: int = 1, model: str = "",
            prov: str = "", tin: int | None = None, tout: int | None = None, tool: str = "",
            attrs: dict[str, object] | None = None) -> str:  # fmt: skip
        self.n += 1
        sid = f"{self.t * 100 + self.n:016x}"
        self.rows.append(
            SpanRow(
                project_id=self.project,
                trace_id=self.tid,
                span_id=sid,
                parent_span_id=parent,
                name=name,
                kind=1,
                start_ns=self.start + off,
                end_ns=self.start + off + dur,
                status_code=status,
                status_message="tool timed out" if status == 2 else "",
                service="invoice-agent",
                attributes=attrs or {},
                events=[],
                columns={
                    "operation": op,
                    "provider": prov,
                    "request_model": model,
                    "response_model": model,
                    "input_tokens": tin,
                    "output_tokens": tout,
                    "tool_name": tool,
                    "agent_name": "auditor" if op == "invoke_agent" else "",
                },
            )
        )
        return sid


def demo_spans(project: str, now_ns: int, traces: int = 24, seed: int = 11) -> list[SpanRow]:
    rng = random.Random(seed)
    rows: list[SpanRow] = []
    for t in range(traces):
        tr = _Trace(project, t, now_ns - (traces - t) * 30 * 60 * 10**9, rows)
        failing = t % 7 == 3
        root = tr.add("", "invoke_agent auditor", 0, 6 * 10**9, op="invoke_agent",
                      attrs={"app.invoice": f"INV-{1000 + t}"})  # fmt: skip
        off = 5 * 10**7
        for step in range(rng.randint(2, 4)):
            model, prov = MODELS[0] if step == 0 else rng.choice(MODELS)
            tin, tout = rng.randint(800, 6000), rng.randint(40, 700)
            chat = tr.add(root, f"chat {model}", off, rng.randint(4 * 10**8, 2 * 10**9), op="chat", model=model,
                          prov=prov, tin=tin, tout=tout,
                          attrs={"gen_ai.input.messages": f"Check invoice INV-{1000 + t}: vendor total and GSTIN.",
                                 "gen_ai.output.messages": "Totals match; GSTIN format valid."})  # fmt: skip
            off += 10**8
            for _ in range(rng.randint(0, 2)):
                tool = rng.choice(TOOLS)
                bad = failing and tool == "post_ledger"
                tr.add(chat, f"execute_tool {tool}", off, rng.randint(10**7, 6 * 10**8), op="execute_tool",
                       tool=tool, status=2 if bad else 1, attrs={"gen_ai.tool.name": tool})  # fmt: skip
                off += 10**8
            off += rng.randint(2 * 10**8, 5 * 10**8)
        if t % 11 == 5:  # one trace whose last span has a parent that never arrived
            tr.add(f"{0xFFFF:016x}", "late child", off, 10**7, op="")
    return rows
