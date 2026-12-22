"""Shared, bounded, change-only queue snapshots for browser subscribers."""

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from fastapi.sse import ServerSentEvent

logger = logging.getLogger("video_dl.events")

# A queue snapshot as sent to the popup; None tells a subscriber the stream has ended.
Snapshot = dict[str, Any]
SubscriberQueue = asyncio.Queue[Snapshot | None]


class QueuePublisher:
    def __init__(
        self,
        snapshot: Callable[[], Snapshot],
        interval: float = 0.25,
        heartbeat: float = 15.0,
    ):
        self.snapshot = snapshot
        self.interval = interval
        self.heartbeat = heartbeat
        self._lock = asyncio.Lock()
        self._subscribers: set[SubscriberQueue] = set()
        self._task: asyncio.Task[None] | None = None
        self._last: Snapshot | None = None
        self._stopped = False

    async def subscribe(self) -> SubscriberQueue:
        queue: SubscriberQueue = asyncio.Queue(maxsize=1)
        async with self._lock:
            if self._stopped:
                queue.put_nowait(None)
                return queue
            # Serialize fresh subscription snapshots against ongoing publication.
            snapshot = await asyncio.to_thread(self.snapshot)
            # Shutdown may finish while the snapshot runs in its worker thread.
            # Do not register a queue or restart publication after that point.
            if self._stopped:
                queue.put_nowait(None)
                return queue
            # Everyone moves to this snapshot: if only the new queue got it and the state then
            # went back to _last, publication would see no change and leave that queue stale.
            self._broadcast(snapshot)
            queue.put_nowait(snapshot)
            self._subscribers.add(queue)
            if self._task is None:
                self._task = asyncio.create_task(self._publish())
        return queue

    async def unsubscribe(self, queue: SubscriberQueue) -> None:
        task = None
        async with self._lock:
            self._subscribers.discard(queue)
            if not self._subscribers and self._task:
                task = self._task
                task.cancel()
                self._task = None
                self._last = None
        if task:
            with suppress(asyncio.CancelledError):
                await task

    def _broadcast(self, snapshot: Snapshot) -> None:
        """Hand every subscriber a snapshot that differs from the last one (call under the lock)."""
        if snapshot == self._last:
            return
        self._last = snapshot
        for queue in self._subscribers:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(snapshot)

    async def _publish(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            async with self._lock:
                try:
                    current = await asyncio.to_thread(self.snapshot)
                except Exception:
                    logger.exception("Queue snapshot failed; retrying")
                    continue
                self._broadcast(current)

    async def stop(self) -> None:
        self._stopped = True
        if self._task:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        for queue in self._subscribers:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(None)
        self._subscribers.clear()

    async def stream(self):
        queue = await self.subscribe()
        try:
            while True:
                try:
                    snapshot = await asyncio.wait_for(
                        queue.get(), timeout=self.heartbeat
                    )
                    if snapshot is None:
                        return
                    yield ServerSentEvent(event="queue", data=snapshot, retry=3000)
                except TimeoutError:
                    yield ServerSentEvent(comment="heartbeat")
        finally:
            await self.unsubscribe(queue)
