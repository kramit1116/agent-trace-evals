"""In-memory sink used by tests and by the dev server when no database is configured.

It models the ClickHouse behaviour that matters: a row with the same key is stored again (a
duplicate part) until deduplicated, and an insert with a known token is ignored.
"""

from __future__ import annotations

from collections.abc import Sequence

from .decode import SpanRow


class MemorySink:
    def __init__(self) -> None:
        self.parts: list[SpanRow] = []
        self.tokens: set[str] = set()

    async def write(self, rows: Sequence[SpanRow], token: str) -> None:
        if token in self.tokens:
            return
        self.tokens.add(token)
        self.parts.extend(rows)

    def distinct(self) -> dict[tuple[str, str, str], SpanRow]:
        """What a deduplicating read sees: the last write for each key."""
        return {r.key(): r for r in self.parts}
