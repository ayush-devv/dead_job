"""A small sliding-window rate limiter for the laptop login (SEC4)."""

from __future__ import annotations

import collections
import time
from collections.abc import Callable

__all__ = ["SlidingWindowLimiter"]


class SlidingWindowLimiter:
    """Allow at most ``max_events`` per ``window_seconds`` per key (in-process)."""

    def __init__(
        self,
        max_events: int,
        window_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 10_000,
    ) -> None:
        if max_events < 1 or window_seconds <= 0:
            msg = "max_events must be >= 1 and window_seconds > 0"
            raise ValueError(msg)
        self._max = max_events
        self._window = window_seconds
        self._clock = clock
        self._max_keys = max_keys
        self._events: dict[str, collections.deque[float]] = {}

    def allow(self, key: str) -> bool:
        """Record one attempt for ``key``; False when the key is over its limit."""
        now = self._clock()
        events = self._events.get(key)
        if events is None:
            if len(self._events) >= self._max_keys:
                self._evict(now)
            events = self._events.setdefault(key, collections.deque())
        while events and now - events[0] >= self._window:
            events.popleft()
        if len(events) >= self._max:
            return False
        events.append(now)
        return True

    def reset(self, key: str) -> None:
        """Forget ``key`` (after a successful login)."""
        self._events.pop(key, None)

    def _evict(self, now: float) -> None:
        stale = [k for k, v in self._events.items() if not v or now - v[-1] >= self._window]
        for key in stale:
            del self._events[key]
        if len(self._events) >= self._max_keys:
            self._events.pop(next(iter(self._events)))
