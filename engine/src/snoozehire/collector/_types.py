"""Small shared type aliases for the collector and inbox packages."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime

__all__ = ["Clock", "Sleeper"]

type Clock = Callable[[], datetime]
"""Returns the current aware UTC time (injected so tests control time)."""

type Sleeper = Callable[[float], Awaitable[None]]
"""Waits the given number of seconds (injected so tests never really sleep)."""
