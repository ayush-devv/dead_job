"""The public portal status matrix (X7, R4, OS4).

Rendered as Markdown from :class:`~snoozehire.contracts.adapters.AdapterHealth`
records (the store keeps them up to date from real runs, R4). The committed
``docs/user/portal-status.md`` is this renderer's output; until an adapter is verified
on a real portal it stays ``untested``.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from pydantic import TypeAdapter

from snoozehire.contracts.adapters import AdapterHealth, AdapterHealthStatus
from snoozehire.contracts.jobs import PortalKind

__all__ = ["KNOWN_ADAPTERS", "load_health", "render_status_matrix"]

KNOWN_ADAPTERS: tuple[tuple[str, PortalKind], ...] = (
    ("linkedin_easy_apply", PortalKind.LINKEDIN),
    ("greenhouse", PortalKind.GREENHOUSE),
    ("lever", PortalKind.LEVER),
    ("workday", PortalKind.WORKDAY),
    ("ashby", PortalKind.ASHBY),
    ("naukri", PortalKind.NAUKRI),
    ("testbed", PortalKind.TESTBED),
)
"""Tier-1 adapters shipped with SnoozeHire (ADR-0005), in display order."""

_MEANING = {
    AdapterHealthStatus.WORKING: "recent real runs succeeded",
    AdapterHealthStatus.DEGRADED: "repeated recent failures; runs fall back to tier 2 or park",
    AdapterHealthStatus.BROKEN: "failing; jobs on this portal are parked",
    AdapterHealthStatus.UNTESTED: "not verified on a real portal yet (offline fixtures only)",
}

_HEALTH_LIST = TypeAdapter(list[AdapterHealth])


def load_health(path: Path) -> list[AdapterHealth]:
    """Read a JSON list of adapter health records."""
    return _HEALTH_LIST.validate_python(json.loads(path.read_text(encoding="utf-8")))


def _day(health: AdapterHealth) -> str:
    return health.last_verified_at.date().isoformat() if health.last_verified_at else "never"


def render_status_matrix(
    healths: Sequence[AdapterHealth],
    *,
    adapters: Sequence[tuple[str, PortalKind]] = KNOWN_ADAPTERS,
    generated: date | None = None,
) -> str:
    """The Markdown page. Adapters without a record are shown as ``untested``."""
    by_name = {h.adapter: h for h in healths}
    names = [name for name, _ in adapters]
    portal_of = dict(adapters)
    extra = sorted(n for n in by_name if n not in portal_of)
    lines = [
        "# Portal status matrix",
        "",
        "Which apply adapters work today (X7). Status comes from real runs: an adapter",
        "that fails repeatedly is marked degraded automatically (R4). Every adapter also",
        "has offline fixture tests that run in CI on every change (X4).",
        "",
    ]
    if generated is not None:
        lines += [f"_Generated {generated.isoformat()}._", ""]
    lines += [
        "| Adapter | Portal | Status | Last verified | Consecutive failures |",
        "|---|---|---|---|---|",
    ]
    for name in [*names, *extra]:
        health = by_name.get(name, AdapterHealth(adapter=name))
        portal = portal_of[name].value if name in portal_of else "other"
        lines.append(
            f"| `{name}` | {portal} | {health.status.value} | {_day(health)} "
            f"| {health.consecutive_failures} |"
        )
    lines += ["", "**Status meanings**", ""]
    lines += [f"- **{status.value}**: {text}" for status, text in _MEANING.items()]
    lines += [
        "",
        "Unknown portals are handled by the generic tier-2 flow and the",
        "`playbook-unknown` skill; a success is proposed as a new adapter for review (X6).",
        'Report a broken portal with the "portal broke" issue template.',
        "",
    ]
    return "\n".join(lines)
