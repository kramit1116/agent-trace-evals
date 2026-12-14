"""Retention: delete spans older than each project's `retention_days`. Run daily (`python -m ate.retention`).

A lightweight DELETE is used (not a partition drop) because a day's partition holds several projects.
Deleted spans cannot be recovered. Datasets built from traces keep their copy of the input, not the spans.
"""

from __future__ import annotations

import time
from typing import Any

import structlog

log = structlog.get_logger()


def purge(client: Any, retention_days: dict[str, int], now_ns: int | None = None) -> dict[str, int]:
    """Returns the number of spans deleted for each project."""
    now = now_ns or time.time_ns()
    deleted: dict[str, int] = {}
    for project, days in retention_days.items():
        if days <= 0:
            raise ValueError("retention_days must be positive")
        cutoff = now - days * 86400 * 10**9
        n = client.query(
            "SELECT count() FROM spans WHERE project_id={p:String} AND start_ns<{c:UInt64}",
            parameters={"p": project, "c": cutoff},
        ).result_rows[0][0]
        if n:
            client.command(
                "DELETE FROM spans WHERE project_id={p:String} AND start_ns<{c:UInt64}",
                parameters={"p": project, "c": cutoff},
                settings={"mutations_sync": 1},
            )
        deleted[project] = int(n)
        log.info("retention_purged", project=project, days=days, spans=int(n))
    return deleted


def main() -> None:
    from .main import _sink, _store

    store = _store()
    if store is None:
        raise SystemExit("POSTGRES_DSN is required: retention is a per-project setting")
    print(purge(_sink().client, store.retention()))


if __name__ == "__main__":
    main()
