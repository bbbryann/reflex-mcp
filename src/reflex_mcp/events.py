"""Async Event Bus for decoupling Reflex MCP components (Event-Driven / OCP / DIP)."""

from __future__ import annotations

import asyncio
import inspect
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import Protocol

from .models import ReflexEvent, ReflexEventType

EventHandler = Callable[[ReflexEvent], None | Awaitable[None]]


class EventBus(Protocol):
    def subscribe(self, event_type: ReflexEventType | None, handler: EventHandler) -> None: ...
    async def publish(self, event: ReflexEvent) -> None: ...


class AsyncEventBus:
    """Lightweight async pub-sub bus; subscribing with None listens to all events."""

    def __init__(self) -> None:
        self._handlers: dict[ReflexEventType | None, list[EventHandler]] = defaultdict(list)

    def subscribe(self, event_type: ReflexEventType | None, handler: EventHandler) -> None:
        self._handlers[event_type].append(handler)

    async def publish(self, event: ReflexEvent) -> None:
        targets = [*self._handlers.get(event.event_type, ()), *self._handlers.get(None, ())]
        for handler in targets:
            try:
                res = handler(event)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                # Event listeners must never break the primary execution pipeline.
                continue
