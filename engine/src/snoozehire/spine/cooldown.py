"""CAPTCHA cool-down: a site that challenged the engine rests, then is tried again slower.

A CAPTCHA or bot check usually means the engine looked too fast or too unusual to the
site. The engine never solves or gets around one (requirements §5.3); it backs off:

* each CAPTCHA or bot wall the engine itself met on a site is a **strike** (counted once
  per park);
* strike *n* within ``caps.captcha_strike_window_days`` pauses the site for
  ``caps.captcha_cooldown_hours[n-1]`` hours. When the list runs out, the engine stops
  retrying that site: its jobs wait in Needs attention for the member;
* after the pause, before an apply run, the set-aside job is unparked and runs again,
  in the visible browser (where the member can solve a check if they happen to be
  there);
* while a site has strikes, the engine starts **at most one** of its jobs per
  :data:`STRUCK_SITE_GAP` (a day); while it rests, none. Strikes older than the window
  drop off, and the pace is normal again. The gap is kept by time, not per apply run:
  apply now runs many times a day (after every search that finds jobs).

LinkedIn and Naukri are never cooled down here: a check there pauses applying for the
member's own account (S7), and only the member releases it.

Kept per member in ``<members root>/<member>/site_cooldowns.json``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from snoozehire.adapters.base import MODEL_REPORT_LABEL
from snoozehire.contracts._base import MemberId
from snoozehire.contracts.config import CapsConfig
from snoozehire.contracts.jobs import JobPosting, LifecycleState, Opportunity, ParkReason
from snoozehire.profile.store import atomic_write, member_dir

__all__ = [
    "COOLED_REASONS",
    "STRUCK_SITE_GAP",
    "SiteCooldowns",
    "SiteStatus",
    "paced",
    "revive_cooled",
    "site_of",
]

_log = logging.getLogger(__name__)

COOLED_REASONS = frozenset({ParkReason.CAPTCHA, ParkReason.BOT_WALL})
"""Parks that count as a strike against the site."""

_OWN_ACCOUNTS = ("linkedin.com", "naukri.com")
"""Sites of the member's own accounts: a check there pauses applying instead (S7)."""

_MAX_COUNTED = 500

STRUCK_SITE_GAP = timedelta(hours=24)
"""At most one job per site with recent strikes starts within this time."""


def site_of(posting: JobPosting) -> str | None:
    """The site a job applies on (its apply page's host), or None for LinkedIn and
    Naukri, which are never cooled down here."""
    host = (urlsplit(posting.apply_route.url or "").hostname or "").lower()
    if not host or any(host == own or host.endswith(f".{own}") for own in _OWN_ACCOUNTS):
        return None
    return host


@dataclass(frozen=True, slots=True)
class SiteStatus:
    """One site's cool-down at a moment."""

    strikes: int
    until: datetime | None
    """When its rest ends (None: not resting, or the engine gave up on it)."""
    gave_up: bool
    """More strikes than pauses: the engine no longer retries the site's jobs."""
    last_try: datetime | None = None
    """When the engine last started one of the site's jobs while it had strikes."""

    def resting(self, now: datetime) -> bool:
        """True while the site may not be tried."""
        return self.gave_up or (self.until is not None and now < self.until)

    def waiting_its_turn(self, now: datetime) -> bool:
        """True while a site with strikes had a job started within the gap."""
        return (
            self.strikes > 0 and self.last_try is not None and now - self.last_try < STRUCK_SITE_GAP
        )


@dataclass(slots=True)
class _Site:
    strikes: list[datetime] = field(default_factory=list[datetime])
    visible: bool = False
    last_try: datetime | None = None


class SiteCooldowns:
    """Each member's site strikes, in ``<root>/<member>/site_cooldowns.json``."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, member_id: str) -> Path:
        return member_dir(self.root, member_id) / "site_cooldowns.json"

    def _load(self, member_id: str) -> tuple[dict[str, _Site], list[str]]:
        path = self._path(member_id)
        if not path.is_file():
            return {}, []
        try:
            raw = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}, []
        data = cast("dict[str, object]", raw) if isinstance(raw, dict) else {}
        sites: dict[str, _Site] = {}
        raw_sites = data.get("sites")
        site_items: dict[str, object] = (
            cast("dict[str, object]", raw_sites) if isinstance(raw_sites, dict) else {}
        )
        for host, value in site_items.items():
            if not isinstance(value, dict):
                continue
            entry = cast("dict[str, object]", value)
            strikes: list[datetime] = []
            raw_strikes = entry.get("strikes")
            for item in cast("list[object]", raw_strikes) if isinstance(raw_strikes, list) else []:
                if isinstance(item, str):
                    try:
                        strikes.append(datetime.fromisoformat(item))
                    except ValueError:
                        continue
            last_try: datetime | None = None
            raw_try = entry.get("last_try")
            if isinstance(raw_try, str):
                try:
                    last_try = datetime.fromisoformat(raw_try)
                except ValueError:
                    last_try = None
            sites[host] = _Site(
                strikes=sorted(strikes), visible=entry.get("visible") is True, last_try=last_try
            )
        counted_raw = data.get("counted")
        counted = [
            c for c in (cast("list[object]", counted_raw) if isinstance(counted_raw, list) else [])
        ]
        return sites, [c for c in counted if isinstance(c, str)]

    def _save(self, member_id: str, sites: dict[str, _Site], counted: list[str]) -> None:
        data = {
            "sites": {
                host: {
                    "strikes": [s.isoformat() for s in site.strikes],
                    "visible": site.visible,
                    "last_try": site.last_try.isoformat() if site.last_try else None,
                }
                for host, site in sorted(sites.items())
            },
            "counted": counted[-_MAX_COUNTED:],
        }
        atomic_write(self._path(member_id), json.dumps(data, indent=2))

    def strike(self, member_id: str, site: str, at: datetime, key: str) -> bool:
        """Count a strike against ``site`` at ``at``, once per ``key`` (a park); the
        site also opens in the visible browser from now on. True when it was new."""
        sites, counted = self._load(member_id)
        if key in counted:
            return False
        entry = sites.setdefault(site, _Site())
        entry.strikes = sorted([*entry.strikes, at])
        entry.visible = True
        self._save(member_id, sites, [*counted, key])
        return True

    def mark_tried(self, member_id: str, site: str, at: datetime) -> None:
        """Record that one of a struck site's jobs was started at ``at``."""
        sites, counted = self._load(member_id)
        sites.setdefault(site, _Site()).last_try = at
        self._save(member_id, sites, counted)

    def status(self, member_id: str, site: str, now: datetime, caps: CapsConfig) -> SiteStatus:
        """The site's cool-down now: strikes within the window and when its rest ends."""
        entry = self._load(member_id)[0].get(site)
        window = timedelta(days=caps.captcha_strike_window_days)
        recent = [s for s in (entry.strikes if entry else []) if now - s <= window]
        last_try = entry.last_try if entry else None
        if not recent:
            return SiteStatus(strikes=0, until=None, gave_up=False, last_try=last_try)
        pauses = caps.captcha_cooldown_hours
        if len(recent) > len(pauses):
            return SiteStatus(strikes=len(recent), until=None, gave_up=True, last_try=last_try)
        until = recent[-1] + timedelta(hours=pauses[len(recent) - 1])
        return SiteStatus(strikes=len(recent), until=until, gave_up=False, last_try=last_try)

    def visible_sites(self, member_id: str) -> set[str]:
        """Sites that showed a check: they open in the visible browser from the start."""
        return {host for host, site in self._load(member_id)[0].items() if site.visible}


async def revive_cooled(
    cooldowns: SiteCooldowns,
    parked: Sequence[Opportunity],
    member_id: MemberId,
    caps: CapsConfig,
    now: datetime,
) -> list[Opportunity]:
    """Count new CAPTCHA and bot-wall parks as strikes, and return the parked jobs whose
    site has rested long enough to try again: one per site (the slower pace). Jobs on a
    site the engine gave up on stay parked for the member."""
    ready: list[Opportunity] = []
    sites_taken: set[str] = set()
    for opp in parked:
        info = opp.parked
        if info is None or info.reason not in COOLED_REASONS:
            continue
        if info.detail.startswith(MODEL_REPORT_LABEL):
            continue  # only a check the engine itself met (never a model's word, S3)
        if opp.state not in {LifecycleState.SCREENED_ELIGIBLE, LifecycleState.PREPARED}:
            continue
        site = site_of(opp.posting)
        if site is None:
            continue
        at = info.parked_at
        key = f"{opp.id}@{at.isoformat()}"
        await asyncio.to_thread(cooldowns.strike, member_id, site, at, key)
        status = await asyncio.to_thread(cooldowns.status, member_id, site, now, caps)
        if status.resting(now) or status.waiting_its_turn(now) or site in sites_taken:
            continue
        sites_taken.add(site)
        ready.append(opp)
    return ready


async def paced(
    cooldowns: SiteCooldowns,
    due: Sequence[Opportunity],
    member_id: MemberId,
    caps: CapsConfig,
    now: datetime,
) -> list[Opportunity]:
    """``due`` without jobs on resting sites, and with at most one job per site that has
    recent strikes per :data:`STRUCK_SITE_GAP` (the slower pace after a check). Starting
    such a job is recorded, so later apply runs the same day leave the site alone."""
    kept: list[Opportunity] = []
    taken: set[str] = set()
    for opp in due:
        site = site_of(opp.posting)
        if site is None:
            kept.append(opp)
            continue
        status = await asyncio.to_thread(cooldowns.status, member_id, site, now, caps)
        if status.resting(now):
            continue
        if status.strikes and (site in taken or status.waiting_its_turn(now)):
            continue
        taken.add(site)
        if status.strikes:
            await asyncio.to_thread(cooldowns.mark_tried, member_id, site, now)
        kept.append(opp)
    return kept
