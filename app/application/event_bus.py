"""In-process bounded pub/sub event bus for SSE live streaming and backpressure."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from app.domain.models import utcnow_iso


@dataclass(frozen=True, slots=True)
class StreamEvent:
    """Envelope published to live SSE subscribers."""

    seq: int | None
    task_id: str
    event_type: str
    payload: dict[str, Any]
    timestamp: str = field(default_factory=utcnow_iso)


@dataclass(slots=True)
class EventBus:
    """Bounded async pub/sub bus partitioned by task_id plus wildcard ('*') subscribers."""

    default_maxsize: int = 256
    _subscribers: dict[str, set[asyncio.Queue[StreamEvent | None]]] = field(
        default_factory=dict, init=False, repr=False
    )
    _closed: bool = field(default=False, init=False, repr=False)

    @property
    def closed(self) -> bool:
        return self._closed

    @staticmethod
    def _push_nowait(
        q: asyncio.Queue[StreamEvent | None],
        item: StreamEvent | None,
        *,
        task_id: str = "*",
    ) -> bool:
        """Push an event without blocking. Returns True if an older event was evicted."""
        evicted = False
        if q.full():
            try:
                q.get_nowait()
                evicted = True
            except asyncio.QueueEmpty:
                pass
        if evicted and item is not None and item.event_type != "STATE_RESYNC":
            # Make room for a STATE_RESYNC signal so SSE clients know to refresh the snapshot.
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            resync = StreamEvent(
                seq=None,
                task_id=task_id,
                event_type="STATE_RESYNC",
                payload={"reason": "queue_overflow"},
            )
            try:
                q.put_nowait(resync)
            except asyncio.QueueFull:
                pass
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            pass
        return evicted

    def close(self) -> None:
        """Signal all active SSE subscribers to close their streams promptly."""
        self._closed = True
        for bucket in list(self._subscribers.values()):
            for q in list(bucket):
                self._push_nowait(q, None)

    def publish(
        self,
        task_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        seq: int | None = None,
        timestamp: str | None = None,
    ) -> StreamEvent:
        evt = StreamEvent(
            seq=seq,
            task_id=task_id,
            event_type=event_type,
            payload=dict(payload or {}),
            timestamp=timestamp or utcnow_iso(),
        )
        targets = (
            list(self._subscribers.get(task_id, ()))
            + list(self._subscribers.get("*", ()))
        )
        for q in targets:
            self._push_nowait(q, evt, task_id=task_id)
        return evt

    @asynccontextmanager
    async def subscribe(
        self, task_id: str | None = None, *, maxsize: int | None = None
    ) -> AsyncIterator[asyncio.Queue[StreamEvent | None]]:
        key = task_id or "*"
        queue: asyncio.Queue[StreamEvent | None] = asyncio.Queue(
            maxsize=max(1, maxsize or self.default_maxsize)
        )
        bucket = self._subscribers.setdefault(key, set())
        bucket.add(queue)
        try:
            yield queue
        finally:
            bucket.discard(queue)
            if not bucket:
                self._subscribers.pop(key, None)

    def subscriber_count(self, task_id: str | None = None) -> int:
        if task_id is None:
            return sum(len(qs) for qs in self._subscribers.values())
        return len(self._subscribers.get(task_id, ()))
