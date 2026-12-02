"""When the member's scheduled modules run next, for the live view (H1).

The crons in ``config.schedules`` are evaluated in the member's own time zone, as the
spine schedules them. ``croniter`` (a DBOS dependency, declared by the engine) ships no
type information, so it is used only here, behind one typed function.
"""

# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false

from __future__ import annotations

from datetime import datetime

from croniter import croniter  # pyright: ignore[reportMissingTypeStubs]

from snoozehire.config.paths import member_zone
from snoozehire.contracts.config import SnoozeHireConfig

__all__ = ["SHOWN_MODULES", "next_runs"]

SHOWN_MODULES = ("apply", "discovery", "mail_monitor")
"""The modules the live view shows a next run for."""


def next_runs(config: SnoozeHireConfig, now: datetime) -> dict[str, str]:
    """``{module: ISO time}`` of each shown module's next run after ``now``; a module
    whose cron cannot be read is left out."""
    local = now.astimezone(member_zone(config))
    runs: dict[str, str] = {}
    for module in SHOWN_MODULES:
        expression = str(getattr(config.schedules, module))
        try:
            moment = croniter(expression, local).get_next(datetime)
        except (ValueError, KeyError):
            continue
        runs[module] = moment.isoformat()
    return runs
