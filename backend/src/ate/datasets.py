"""Immutable dataset versions. The version id is a hash of the sorted items, so equal content is the
same version and a changed item can never silently change an old run."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass

from .evaluators import Item


def item_json(i: Item) -> str:
    return json.dumps(
        {"id": i.id, "input": i.input, "reference": i.reference, "metadata": dict(i.metadata)},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )  # fmt: skip


@dataclass(frozen=True)
class DatasetVersion:
    name: str
    items: tuple[Item, ...]

    @property
    def version(self) -> str:
        h = hashlib.sha256()
        for line in sorted(item_json(i) for i in self.items):
            h.update(line.encode())
            h.update(b"\n")
        return h.hexdigest()[:12]

    def with_items(self, add: Iterable[Item] = (), remove: Iterable[str] = ()) -> DatasetVersion:
        """Editing returns a new version; this one is untouched."""
        drop = set(remove)
        kept = [i for i in self.items if i.id not in drop and i.id not in {a.id for a in add}]
        return DatasetVersion(self.name, tuple(kept) + tuple(add))

    def ref(self) -> str:
        return f"{self.name}@{self.version}"


def make(name: str, items: Iterable[Item]) -> DatasetVersion:
    items = tuple(items)
    ids = [i.id for i in items]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate item ids")
    return DatasetVersion(name, items)
