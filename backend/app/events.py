"""Asynchronous in-process event bus backing WebSocket broadcasts and audit hooks."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field


class EventEnvelope(BaseModel):
    """Structured event published across JARVIS subsystems and WebSocket clients."""

    event_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    topic: str
    source: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    payload: dict[str, Any] = Field(default_factory=dict)


class EventBus:
    """Thread-safe async fan-out event bus for real-time event streaming."""

    def __init__(self, max_queue_size: int = 256) -> None:
        self._max_queue_size = max_queue_size
        self._subscribers: dict[str, tuple[asyncio.Queue[EventEnvelope], set[str] | None]] = {}
        self._lock = asyncio.Lock()

    async def publish(
        self, topic: str, source: str, payload: dict[str, Any] | None = None
    ) -> EventEnvelope:
        """Publish an event to all matching subscribers."""
        envelope = EventEnvelope(topic=topic, source=source, payload=payload or {})
        async with self._lock:
            subscribers = list(self._subscribers.values())

        for queue, topic_prefixes in subscribers:
            if topic_prefixes is not None and not any(topic.startswith(p) for p in topic_prefixes):
                continue
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(envelope)
            except asyncio.QueueFull:
                pass
        return envelope

    @asynccontextmanager
    async def subscribe(
        self, topics: set[str] | None = None
    ) -> AsyncIterator[asyncio.Queue[EventEnvelope]]:
        """Subscribe to events matching optional topic prefixes."""
        sub_id = uuid.uuid4().hex
        queue: asyncio.Queue[EventEnvelope] = asyncio.Queue(maxsize=self._max_queue_size)
        async with self._lock:
            self._subscribers[sub_id] = (queue, topics)
        try:
            yield queue
        finally:
            async with self._lock:
                self._subscribers.pop(sub_id, None)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)
