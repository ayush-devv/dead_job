"""Run windows in the member's time zone (H10, S1, TM7).

A member with a run window (for example 23:00-06:00) only runs jobs inside it; outside
it, scheduled ticks do nothing and job workflows stop before any model step. Keeping
the machine awake during the window is the deploy module's helper (H10).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from snoozehire.contracts.config import RunWindow, SnoozeHireConfig

__all__ = ["next_window_start", "seconds_until_window", "window_open"]


def window_open(config: SnoozeHireConfig, now: datetime) -> bool:
    """True when the member has no run window or ``now`` is inside it."""
    return config.run_window is None or config.run_window.contains(now)


def next_window_start(window: RunWindow, now: datetime) -> datetime:
    """The next moment the window opens, at or after ``now`` (aware, UTC).

    Returns ``now`` when the window is already open.
    """
    if window.contains(now):
        return now
    zone = ZoneInfo(window.timezone)
    local = now.astimezone(zone)
    for offset in range(0, 8):
        day = (local + timedelta(days=offset)).date()
        candidate = datetime.combine(day, window.start, tzinfo=zone)
        if candidate > local and candidate.weekday() in window.days:
            return candidate.astimezone(now.tzinfo or ZoneInfo("UTC"))
    msg = "a run window must open within a week"  # unreachable: days is never empty
    raise ValueError(msg)


def seconds_until_window(config: SnoozeHireConfig, now: datetime) -> float:
    """Seconds until the member's window opens (0 when open or without a window)."""
    window = config.run_window
    if window is None or window.contains(now):
        return 0.0
    return max((next_window_start(window, now) - now).total_seconds(), 0.0)
