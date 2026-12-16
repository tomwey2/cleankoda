"""Resumable per-task event hub supporting multi-subscriber fan-out and Last-Event-ID replay."""

import asyncio
from collections.abc import AsyncGenerator
from typing import Any

from cleankoda.shared.events import AgentEvent, AgentEventType


class TaskEventHub:
    """In-memory event log and fan-out hub for resumable SSE and decoupled UI streaming."""

    def __init__(self, task_id: str) -> None:
        self.task_id: str = task_id
        self._history: list[AgentEvent] = []
        self._subscribers: set[asyncio.Queue[AgentEvent | None]] = set()
        self._next_seq: int = 1
        self._closed: bool = False

    @property
    def is_closed(self) -> bool:
        """Return True if the task stream has been closed."""
        return self._closed

    @property
    def latest_seq(self) -> int:
        """Return the highest sequence number published so far (0 if empty)."""
        return self._next_seq - 1

    def publish(
        self,
        event_type: AgentEventType,
        data: dict[str, Any] | None = None,
    ) -> AgentEvent:
        """Assign a monotonic seq, append to history, and deliver to all live subscribers."""
        event = AgentEvent(
            seq=self._next_seq,
            task_id=self.task_id,
            event_type=event_type,
            data=data or {},
        )
        self._next_seq += 1
        self._history.append(event)
        for queue in list(self._subscribers):
            queue.put_nowait(event)
        return event

    def publish_event(self, event: AgentEvent) -> AgentEvent:
        """Publish an existing AgentEvent while assigning this hub's task_id and monotonic seq."""
        return self.publish(event.event_type, dict(event.data))

    def close(self) -> None:
        """Close the event stream and signal completion to all live subscribers."""
        if self._closed:
            return
        self._closed = True
        for queue in list(self._subscribers):
            queue.put_nowait(None)

    def history(self, after_seq: int = 0) -> list[AgentEvent]:
        """Return all historical events with seq > after_seq."""
        return [e for e in self._history if e.seq > after_seq]

    async def subscribe(self, after_seq: int = 0) -> AsyncGenerator[AgentEvent, None]:
        """Replay historical events after `after_seq`, then stream live events until closed."""
        queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue()
        if not self._closed:
            self._subscribers.add(queue)

        last_sent_seq = after_seq
        try:
            for event in list(self._history):
                if event.seq > last_sent_seq:
                    last_sent_seq = event.seq
                    yield event

            if self._closed:
                return

            while True:
                item = await queue.get()
                if item is None:
                    break
                if item.seq <= last_sent_seq:
                    continue
                last_sent_seq = item.seq
                yield item
        finally:
            self._subscribers.discard(queue)
