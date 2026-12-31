from __future__ import annotations

import asyncio
import contextlib
import weakref
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field

DEFAULT_EVENT_QUEUE_SIZE: int = 100
DEFAULT_MAX_SUBSCRIBERS: int = 12


class TooManySubscribersError(Exception):
    """Raised when active SSE subscriber count reaches the safe concurrency cap."""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class AppEvent(BaseModel):
    """Structured real-time event fanned out to SSE subscribers."""

    type: str
    ts: str = Field(default_factory=_utc_now_iso)
    payload: dict[str, Any] = Field(default_factory=dict)


@runtime_checkable
class Notifier(Protocol):
    """Async notification sink protocol implemented by EventBus and optional extensions."""

    async def notify(self, event: AppEvent) -> None: ...


class EventSubscription(AsyncIterator[AppEvent]):
    """Bounded async iterator/context manager backed by a single EventBus subscriber queue."""

    def __init__(
        self,
        bus: EventBus,
        queue: asyncio.Queue[AppEvent],
        bus_close_event: asyncio.Event,
        *,
        already_closed: bool = False,
    ) -> None:
        self._bus = bus
        self._queue = queue
        self._bus_close_event = bus_close_event
        self._local_close_event = asyncio.Event()
        self._closed = already_closed
        if already_closed:
            self._local_close_event.set()
            self._finalizer: (
                weakref.finalize[[asyncio.Queue[AppEvent]], EventSubscription] | None
            ) = None
        else:
            self._finalizer = weakref.finalize(self, bus._unsubscribe, queue)

    def __aiter__(self) -> EventSubscription:
        return self

    async def __aenter__(self) -> EventSubscription:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def _detach(self) -> None:
        if not self._closed:
            self._closed = True
            self._local_close_event.set()
            if self._finalizer is not None:
                self._finalizer.detach()
                self._finalizer = None
            self._bus._unsubscribe(self._queue)

    async def aclose(self) -> None:
        """Unregister this subscriber from its EventBus cleanly."""
        self._detach()

    async def __anext__(self) -> AppEvent:
        if self._closed:
            raise StopAsyncIteration

        if not self._queue.empty():
            return self._queue.get_nowait()

        if self._bus.is_closed:
            await self.aclose()
            raise StopAsyncIteration

        get_task: asyncio.Task[AppEvent] = asyncio.create_task(self._queue.get())
        bus_close_task: asyncio.Task[bool] = asyncio.create_task(self._bus_close_event.wait())
        local_close_task: asyncio.Task[bool] = asyncio.create_task(
            self._local_close_event.wait()
        )
        all_tasks: tuple[asyncio.Task[Any], ...] = (get_task, bus_close_task, local_close_task)

        try:
            done, pending = await asyncio.wait(
                all_tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        except BaseException:
            self._detach()
            for task in all_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*all_tasks, return_exceptions=True)
            raise

        if local_close_task in done and self._closed:
            if get_task in done and not get_task.cancelled():
                with contextlib.suppress(Exception):
                    get_task.result()
            raise StopAsyncIteration

        if get_task in done and not get_task.cancelled():
            return get_task.result()

        if not self._closed and not self._queue.empty():
            return self._queue.get_nowait()

        await self.aclose()
        raise StopAsyncIteration


class EventBus:
    """In-memory bounded fan-out event bus for Server-Sent Events (SSE)."""

    def __init__(
        self,
        *,
        max_queue_size: int = DEFAULT_EVENT_QUEUE_SIZE,
        max_subscribers: int = DEFAULT_MAX_SUBSCRIBERS,
    ) -> None:
        if max_queue_size < 1:
            raise ValueError(f"max_queue_size must be >= 1, got {max_queue_size}")
        if max_subscribers < 1:
            raise ValueError(f"max_subscribers must be >= 1, got {max_subscribers}")
        self._max_queue_size = max_queue_size
        self._max_subscribers = max_subscribers
        self._subscribers: set[asyncio.Queue[AppEvent]] = set()
        self._closed = False
        self._close_event = asyncio.Event()

    @property
    def max_subscribers(self) -> int:
        return self._max_subscribers

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    @property
    def is_closed(self) -> bool:
        return self._closed

    def _unsubscribe(self, queue: asyncio.Queue[AppEvent]) -> None:
        self._subscribers.discard(queue)

    def publish(self, event: AppEvent) -> None:
        """Fan out an event to all subscribers without ever blocking on slow consumers."""
        if self._closed:
            return
        for queue in list(self._subscribers):
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(event)

    def publish_event(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
    ) -> AppEvent:
        """Create and publish an AppEvent with a UTC ISO-8601 timestamp."""
        event = AppEvent(
            type=event_type,
            ts=_utc_now_iso(),
            payload=dict(payload) if payload is not None else {},
        )
        self.publish(event)
        return event

    async def notify(self, event: AppEvent) -> None:
        """Notifier protocol implementation delegating to non-blocking publish()."""
        self.publish(event)

    def subscribe(self) -> EventSubscription:
        """Register a bounded subscriber queue immediately and return an async iterator."""
        queue: asyncio.Queue[AppEvent] = asyncio.Queue(maxsize=self._max_queue_size)
        if self._closed:
            return EventSubscription(
                self,
                queue,
                self._close_event,
                already_closed=True,
            )
        if len(self._subscribers) >= self._max_subscribers:
            raise TooManySubscribersError(
                f"Active SSE subscriber limit reached ({self._max_subscribers})"
            )
        self._subscribers.add(queue)
        return EventSubscription(self, queue, self._close_event)

    def close(self) -> None:
        """Signal all active subscribers to terminate cleanly."""
        if self._closed:
            return
        self._closed = True
        self._close_event.set()
        self._subscribers.clear()


__all__ = [
    "AppEvent",
    "DEFAULT_EVENT_QUEUE_SIZE",
    "DEFAULT_MAX_SUBSCRIBERS",
    "EventBus",
    "EventSubscription",
    "Notifier",
    "TooManySubscribersError",
]
