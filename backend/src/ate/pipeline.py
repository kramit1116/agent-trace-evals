"""Bounded queue and batch writer. A request is acknowledged only after its rows are stored."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from typing import Protocol

from .decode import SpanRow


class Sink(Protocol):
    async def write(self, rows: Sequence[SpanRow], token: str) -> None:
        """Store the rows atomically. `token` is the same for a retry of the same batch."""


class QueueFull(Exception):
    pass


class WriteFailed(Exception):
    pass


class Pipeline:
    def __init__(
        self,
        sink: Sink,
        *,
        max_rows: int = 200_000,
        batch_rows: int = 5000,
        batch_ms: int = 100,
        max_attempts: int = 3,
    ) -> None:
        self.sink = sink
        self.max_rows = max_rows
        self.batch_rows = batch_rows
        self.batch_s = batch_ms / 1000
        self.max_attempts = max_attempts
        self.pending_rows = 0
        self._q: asyncio.Queue[tuple[list[SpanRow], asyncio.Future[None]]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._seq = 0
        self.batches_written = 0
        self.batches_failed = 0

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Flush what is queued, then stop."""
        if self._task:
            while self.pending_rows:
                await asyncio.sleep(0.005)
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def submit(self, rows: list[SpanRow]) -> None:
        """Queue rows and wait until they are committed. Raises QueueFull at once if there is no room."""
        if not rows:
            return
        if self.pending_rows + len(rows) > self.max_rows:
            raise QueueFull
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.pending_rows += len(rows)
        self._q.put_nowait((rows, fut))
        await fut

    async def _run(self) -> None:
        while True:
            items = [await self._q.get()]
            count = len(items[0][0])
            deadline = time.monotonic() + self.batch_s
            while count < self.batch_rows:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                try:
                    item = await asyncio.wait_for(self._q.get(), left)
                except TimeoutError:
                    break
                items.append(item)
                count += len(item[0])
            await self._flush(items)

    async def _flush(self, items: list[tuple[list[SpanRow], asyncio.Future[None]]]) -> None:
        rows = [r for rs, _ in items for r in rs]
        self._seq += 1
        token = f"{id(self)}-{self._seq}"
        error: Exception | None = None
        for attempt in range(self.max_attempts):
            try:
                await self.sink.write(rows, token)
                error = None
                break
            except Exception as e:  # noqa: BLE001  the sink decides what is retryable
                error = e
                await asyncio.sleep(0.05 * (2**attempt))
        self.pending_rows -= len(rows)
        if error is None:
            self.batches_written += 1
        else:
            self.batches_failed += 1
        for _, fut in items:
            if fut.done():
                continue
            if error is None:
                fut.set_result(None)
            else:
                fut.set_exception(WriteFailed(str(error)))
