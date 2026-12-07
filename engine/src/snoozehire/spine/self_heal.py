"""Parked jobs the engine can settle on its own, before each apply run.

Two kinds of park need no member:

* **Engine faults** (``selector_broken``, ``stuck``, ``low_confidence``,
  ``adapter_failed``, ``unknown_portal``, ``upload_blocked``) mean the engine could not
  drive the page. Each park records the engine version it happened under
  (``ParkInfo.engine_version``, see :mod:`snoozehire.engine_version`). When the
  installed engine differs from that version, the job is unparked once so the next run
  tries it with the new code. BF6 ("never repeat an action that changed nothing")
  holds: the engine itself changed, so the retry is not the same action again. A job
  is retried at most once per engine version and :data:`MAX_ENGINE_RETRIES` times a
  day (kept in ``<data_root>/<member>/engine_retries.json``), so it can never loop
  within a day. The cap is per day, not for good: the version is a hash of the engine's
  source, and a day of development installs once used up a job's retries for ever. A
  park with no recorded version (parked before versions were recorded) counts as an
  older engine and is retried once.

  Retries go one portal at a time, as a canary: one job per portal is retried and the
  portal's other jobs wait until it has run. If it parks again with an engine fault
  under the same engine, they wait for the next engine; if it went through, the next
  one is retried. So an engine that did not fix a portal costs one more failure
  there, not a burst of them that would pause apply (R4, H7).

  Two engine-fault parks are not retried: one whose report says the browser refused
  the site as outside the job's allowed hosts (a new engine opens the same site no
  more than the old one; the member allows it or applies by hand), and, while less
  than :data:`LINKEDIN_RESERVE` of the day's LinkedIn action budget is left, any job
  that applies on LinkedIn: seen live, five installs in a day retried the same failing
  LinkedIn jobs four or five times each, the budget ran out by noon and nine other
  LinkedIn jobs failed on it.
* **Dead postings**: a park whose detail says the job is gone ("this job has expired",
  "position has been filled", a 404...) closes the job (``screened_closed``) with an
  audit note instead of waiting in the member's queue (:mod:`.dead_posting`).

* **Hard stops the engine no longer makes**: a ``scam_suspected`` or ``sensitive_field``
  park the engine made on a field label (``sensitive field: <label>``) is retried when
  the current rules no longer stop on that label (seen live: "Do you have experience
  building payment systems?" was taken for a request for payment data).
* **Bot checks taken for a site to allow**: a ``site_not_allowed`` park whose refused
  host is a bot check (``validate.perfdrive.com``) is re-parked as a bot wall, so the
  cool-down retries it.

Never retried here: ``unconfirmed_submit`` (BF2: the member checks first), CAPTCHA and
bot walls (the cool-down in :mod:`.cooldown` handles them), sign-ins, codes, a site
outside the allowed hosts, budgets, other suspected scams, questions (:mod:`.revive`),
and parks the collector made (``step="collector"``: a screening judgment, not a run).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from datetime import date
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from snoozehire.adapters.fields import sensitive_reason
from snoozehire.browser.linkedin import is_linkedin_host
from snoozehire.browser.walls import is_bot_wall_host
from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.contracts.jobs import (
    LifecycleState,
    Opportunity,
    ParkInfo,
    ParkReason,
    PortalKind,
    can_transition,
)
from snoozehire.contracts.policy import (
    AuditEvent,
    BudgetCharge,
    BudgetKind,
    ModuleName,
    PolicyRefusal,
    SideEffectKind,
    SideEffectRequest,
)
from snoozehire.engine_version import current_engine_version
from snoozehire.profile.store import atomic_write, member_dir

from .dead_posting import CLOSABLE_PARKS, closing_note, dead_posting_phrase
from .services import JobServices

__all__ = [
    "ENGINE_FAULT_REASONS",
    "LINKEDIN_RESERVE",
    "MAX_ENGINE_RETRIES",
    "EngineRetries",
    "audit_dead_posting",
    "heal_parked",
]

_log = logging.getLogger(__name__)

_ACTOR = "engine"

ENGINE_FAULT_REASONS = frozenset(
    {
        ParkReason.SELECTOR_BROKEN,
        ParkReason.STUCK,
        ParkReason.LOW_CONFIDENCE,
        ParkReason.ADAPTER_FAILED,
        ParkReason.UNKNOWN_PORTAL,
        ParkReason.UPLOAD_BLOCKED,
    }
)
"""Parks that mean the engine could not drive the page: retried on a new engine."""

MAX_ENGINE_RETRIES = 3
"""Engine-version retries per job and day (any number of days)."""

LINKEDIN_RESERVE = 0.25
"""The share of the day's ``linkedin_actions_per_day`` that must be left for a LinkedIn
job to be retried here; below it the day's own runs keep what is left."""

_REFUSED_SITE = re.compile(
    r"allowed[_ ]?hosts?|not pinned|pinned hosts?|off[- ]domain"
    r"|refused (?:the |a |this )?navigation|navigation (?:was |is )?refused",
    re.IGNORECASE,
)
"""A park report that says the browser refused the site as outside the allowed hosts
(seen live: "not in allowed_hosts. The browser refused the navigation", "not an
allowed host"). The model's words, so only ever a reason *not* to retry."""

_COLLECTOR_STEP = "collector"
_HELD_FOR_APPROVAL = "ready to submit"
"""The H6 hold (``other``): the member approves the submit; never settled here."""

_HEAL_STATES = (LifecycleState.SCREENED_ELIGIBLE, LifecycleState.PREPARED)


class EngineRetries:
    """Each job's engine-version retries, in ``<root>/<member>/engine_retries.json``:
    ``{opportunity: {"count": n, "day": "YYYY-MM-DD", "last_version": v}}``, where
    ``count`` is the retries made on ``day``. An entry with no day (written before the
    cap was daily) counts as an earlier day."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, member_id: str) -> Path:
        return member_dir(self.root, member_id) / "engine_retries.json"

    def _load(self, member_id: str) -> dict[str, dict[str, object]]:
        path = self._path(member_id)
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        items = cast("dict[str, object]", raw)
        return {k: cast("dict[str, object]", v) for k, v in items.items() if isinstance(v, dict)}

    def retried_under(self, member_id: str, version: str) -> set[str]:
        """The jobs last retried under ``version``."""
        return {k for k, v in self._load(member_id).items() if v.get("last_version") == version}

    @staticmethod
    def _used_on(entry: dict[str, object], day: date) -> int:
        """The retries ``entry`` counts on ``day`` (none on another day)."""
        count = entry.get("count")
        if entry.get("day") != day.isoformat() or not isinstance(count, int):
            return 0
        return count

    def allows(self, member_id: str, opportunity_id: str, version: str, day: date) -> bool:
        """True when the job was not yet retried under ``version`` and has retries left
        on ``day``."""
        entry = self._load(member_id).get(opportunity_id, {})
        used = self._used_on(entry, day)
        return used < MAX_ENGINE_RETRIES and entry.get("last_version") != version

    def record(self, member_id: str, opportunity_id: str, version: str, day: date) -> int:
        """Count one retry under ``version`` on ``day``; returns the job's retries that
        day so far."""
        data = self._load(member_id)
        used = self._used_on(data.get(opportunity_id, {}), day) + 1
        data[opportunity_id] = {"count": used, "day": day.isoformat(), "last_version": version}
        atomic_write(self._path(member_id), json.dumps(data, indent=2, sort_keys=True))
        return used


async def audit_dead_posting(
    services: JobServices,
    member_id: MemberId,
    opportunity_id: OpportunityId,
    phrase: str,
    note: str,
) -> None:
    """Record that the engine closed a dead posting; a failed audit never stops it."""
    if services.audit is None:
        return
    try:
        await services.audit.record(
            AuditEvent(
                member_id=member_id,
                actor=_ACTOR,
                action="apply.dead_posting.closed",
                target=opportunity_id,
                outcome=LifecycleState.SCREENED_CLOSED.value,
                reason=note[:500],
                details={"phrase": phrase[:200], "unverified": "unverified" in note},
            )
        )
    except Exception:
        _log.warning("could not audit the dead posting %s", opportunity_id, exc_info=True)


async def heal_parked(services: JobServices, member_id: MemberId) -> list[OpportunityId]:
    """Close the member's parked dead postings and unpark engine-fault parks made under
    another engine version (see the module docstring); returns the jobs settled. Never
    raises: a failure leaves the job parked."""
    try:
        parked = await services.store.list_for_member(
            member_id, states=list(_HEAL_STATES), parked=True, limit=500
        )
    except Exception:
        _log.warning("could not list parked jobs to settle", exc_info=True)
        return []
    version = await asyncio.to_thread(current_engine_version)  # hashes once per process
    retries = EngineRetries(services.data_root)
    try:
        retried = await asyncio.to_thread(retries.retried_under, member_id, version)
    except Exception:
        _log.warning("could not read the engine retries", exc_info=True)
        return []
    try:
        waiting = await services.store.list_for_member(
            member_id, states=list(_HEAL_STATES), parked=False, limit=1000
        )
    except Exception:
        _log.warning("could not list the jobs waiting to run", exc_info=True)
        return []
    # portals whose retried job has not run yet (its canary is pending), or ran on this
    # engine and failed again: their other jobs wait
    held = {_portal_of(opp) for opp in waiting if opp.id in retried}
    held |= {
        _portal_of(opp)
        for opp in parked
        if opp.id in retried
        and opp.parked is not None
        and opp.parked.reason in ENGINE_FAULT_REASONS
        and opp.parked.engine_version == version
    }
    settled: list[OpportunityId] = []
    linkedin_low: bool | None = None  # checked once, when a LinkedIn job is due
    for opp in parked:
        try:
            if (
                await _close_dead(services, member_id, opp)
                or await _retry_cleared_stop(services, member_id, opp)
                or await _rewall(services, member_id, opp)
            ):
                settled.append(opp.id)
                continue
            if _on_linkedin(opp):
                if linkedin_low is None:
                    linkedin_low = await _linkedin_budget_low(services, member_id)
                if linkedin_low:
                    continue
            if await _retry_daily_budget(services, member_id, opp):
                settled.append(opp.id)
                continue
            portal = _portal_of(opp)
            if portal in held:
                continue
            if await _retry(services, member_id, opp, version, retries):
                held.add(portal)  # one canary per portal and pass
                settled.append(opp.id)
        except Exception:
            _log.warning("could not settle the parked job %s", opp.id, exc_info=True)
    return settled


_DAILY_BUDGET_ERRORS = ("linkedin_budget_exhausted", "naukri_budget_exhausted")
"""BF9 park details whose last error was a daily site budget: a quota, not a fault."""


async def _retry_daily_budget(services: JobServices, member_id: MemberId, opp: Opportunity) -> bool:
    """Unpark a job parked because a daily site budget (LinkedIn's actions) ran out,
    once a new day has begun. Seen live: ten LinkedIn jobs were retried within the day,
    met the same used-up budget each time and stayed parked for good, though the budget
    renews every day. Never raises a budget (S1): the job waits for the new day's one."""
    info = opp.parked
    if info is None or not _settleable(opp) or info.reason is not ParkReason.OTHER:
        return False
    if not any(code in info.detail for code in _DAILY_BUDGET_ERRORS):
        return False
    if info.parked_at.date() >= services.clock().date():
        return False
    await services.store.unpark(
        member_id, opp.id, resolution="a new day: the daily site budget renewed"
    )
    _log.info("retrying %s: its daily site budget renewed", opp.id)
    return True


def _on_linkedin(opp: Opportunity) -> bool:
    """True for a job whose apply flow spends LinkedIn actions (S1)."""
    route = opp.posting.apply_route
    host = urlsplit(route.url or "").hostname or ""
    return route.portal is PortalKind.LINKEDIN or is_linkedin_host(host)


async def _linkedin_budget_low(services: JobServices, member_id: MemberId) -> bool:
    """True when less than :data:`LINKEDIN_RESERVE` of today's LinkedIn action budget
    is left (a dry check: nothing is charged), or when that cannot be told."""
    cap = services.config.get(member_id).caps.linkedin_actions_per_day
    reserve = BudgetCharge(
        kind=BudgetKind.LINKEDIN_ACTIONS_PER_DAY, amount=max(1.0, math.ceil(cap * LINKEDIN_RESERVE))
    )
    request = SideEffectRequest(
        kind=SideEffectKind.LINKEDIN_ACTION,
        member_id=member_id,
        module=ModuleName.APPLY,
        charges=[reserve],
        reason="self-heal: is enough LinkedIn budget left for a retry?",
    )
    try:
        decision = await services.policy.check(request)
    except Exception:
        _log.warning("could not check the LinkedIn budget; no LinkedIn retries", exc_info=True)
        return True
    return decision.refusal is PolicyRefusal.CAP_REACHED


def _portal_of(opp: Opportunity) -> str:
    """The portal a job applies on; an unknown portal is told apart by its host."""
    route = opp.posting.apply_route
    if route.portal is not PortalKind.UNKNOWN:
        return route.portal.value
    return (urlsplit(route.url or "").hostname or "").lower()


def _settleable(opp: Opportunity) -> bool:
    info = opp.parked
    return info is not None and opp.state in _HEAL_STATES and info.step != _COLLECTOR_STEP


async def _close_dead(services: JobServices, member_id: MemberId, opp: Opportunity) -> bool:
    """Close a parked job whose park says the posting is gone."""
    info = opp.parked
    if info is None or not _settleable(opp) or info.reason not in CLOSABLE_PARKS:
        return False
    if info.detail.startswith(_HELD_FOR_APPROVAL):
        return False
    phrase = dead_posting_phrase(info.detail)
    if phrase is None or not can_transition(opp.state, LifecycleState.SCREENED_CLOSED):
        return False
    note = closing_note(info.detail, phrase)
    await services.store.transition(
        member_id, opp.id, LifecycleState.SCREENED_CLOSED, reason=note, actor=_ACTOR
    )
    await services.store.unpark(member_id, opp.id, resolution=f"closed: {note}"[:500])
    await audit_dead_posting(services, member_id, opp.id, phrase, note)
    _log.info("closed %s: dead posting (%s)", opp.id, phrase)
    return True


async def _rewall(services: JobServices, member_id: MemberId, opp: Opportunity) -> bool:
    """Re-park as a bot wall a ``site_not_allowed`` park whose refused host (the
    browser's record, never the model's words) is a bot check, so the cool-down in
    :mod:`.cooldown` tries the job again (seen live: ``validate.perfdrive.com``)."""
    info = opp.parked
    if info is None or not _settleable(opp) or info.reason is not ParkReason.SITE_NOT_ALLOWED:
        return False
    if info.host is None or not is_bot_wall_host(info.host):
        return False
    await services.store.park(
        member_id,
        opp.id,
        ParkInfo(
            reason=ParkReason.BOT_WALL,
            detail=f"the apply link leads to {info.host}, a bot check",
            action="apply by hand or retry later",
            step=info.step,
        ),
    )
    _log.info("re-parked %s as a bot wall (%s)", opp.id, info.host)
    return True


_HARD_STOPS = frozenset({ParkReason.SCAM_SUSPECTED, ParkReason.SENSITIVE_FIELD})
_HARD_STOP_PREFIX = "sensitive field: "
"""The detail of the engine's own BF7 hard stop on a field (``adapters.base``)."""


async def _retry_cleared_stop(services: JobServices, member_id: MemberId, opp: Opportunity) -> bool:
    """Unpark a BF7 hard stop the engine made on a field label that the current rules
    no longer stop on (the label is the engine's own text, never a model's words)."""
    info = opp.parked
    if info is None or not _settleable(opp) or info.reason not in _HARD_STOPS:
        return False
    if info.step != "fill" or not info.detail.startswith(_HARD_STOP_PREFIX):
        return False
    if sensitive_reason(info.detail.removeprefix(_HARD_STOP_PREFIX)) is not None:
        return False
    await services.store.unpark(
        member_id,
        opp.id,
        resolution=f"the field is not a {info.reason.value} under the current rules; retrying",
    )
    _log.info("retrying %s: its field is no longer a hard stop", opp.id)
    return True


async def _retry(
    services: JobServices,
    member_id: MemberId,
    opp: Opportunity,
    version: str,
    retries: EngineRetries,
) -> bool:
    """Unpark an engine-fault park made under another engine, within the cap."""
    info = opp.parked
    if info is None or not _settleable(opp):
        return False
    if info.reason not in ENGINE_FAULT_REASONS or info.engine_version == version:
        return False
    if info.host or _REFUSED_SITE.search(info.detail):
        return False  # the site is not allowed: a new engine does not change that
    today = services.clock().date()
    if not await asyncio.to_thread(retries.allows, member_id, opp.id, version, today):
        return False
    used = await asyncio.to_thread(retries.record, member_id, opp.id, version, today)
    await services.store.unpark(
        member_id,
        opp.id,
        resolution=(
            f"the engine changed since it parked ({info.reason.value}); "
            f"retry {used} of {MAX_ENGINE_RETRIES} today"
        ),
    )
    _log.info("retrying %s on the new engine (%s)", opp.id, info.reason.value)
    return True
