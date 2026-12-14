"""`python -m ate.seed`: load the demo project and traces into the running databases (idempotent)."""

from __future__ import annotations

import asyncio
import os
import time

from .demo import demo_spans
from .main import _sink, _store


def main() -> None:
    project = os.environ.get("DEMO_PROJECT", "demo")
    sink = _sink()
    sink.create_schema()
    store = _store()
    if store:
        store.create_project(project)
    # trace ids are fixed, and a retry with the same token is ignored by ClickHouse, so seeding twice is safe
    now = int(time.time() * 1e9)
    day = now // (86400 * 10**9)
    asyncio.run(sink.write(demo_spans(project, now), f"demo-seed-{project}-{day}"))
    print(f"seeded demo traces into project {project!r}")


if __name__ == "__main__":
    main()
