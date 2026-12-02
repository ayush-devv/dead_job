"""The live view: the engine at work as a small 3D city (``/live``), and the state it
polls (``/live/state``).

Each of the member's current jobs is a building with the company's name on its sign;
the engine is a character that walks to the job it is working on while the page shows
each step: checking the posting, reading the job, tailoring the resume (with its ATS
score), opening the site, filling the form, entering a code, submitting. Between runs
the city lives on: it shows when the next runs are, today's mail by category, and new
jobs as they are found. The page polls ``/live/state`` every second while a run is on
and every few seconds otherwise.

The state holds only the member's own jobs (company, title, state, why a job waits and
the question it waits on), the engine's step and action names from
:class:`~snoozehire.live.LiveBoard` turned into plain-language labels here, mail counts
by category and the AI turns each job used. No value the engine typed, no mail subject
or sender, no page text beyond the parked question the Needs attention page shows too,
and no model output is ever in it. Company names, job titles and questions come from
postings and pages: the page puts them in with ``textContent`` and on canvas only,
never as markup. Every action the page offers goes to the console's existing routes
(Needs attention, Run controls) with the CSRF token, like their own forms.
"""

from __future__ import annotations

import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from snoozehire.adapters.base import needs_answer_question
from snoozehire.config.paths import member_zone
from snoozehire.contracts._base import utc_now
from snoozehire.contracts.driver import ModelTier
from snoozehire.contracts.jobs import LifecycleState, Opportunity, ParkReason
from snoozehire.contracts.policy import BudgetKind, ModuleName
from snoozehire.live import LiveEvent

from ..auth import CurrentUser
from ..context import ConsoleDeps, get_console
from ..schedules import next_runs
from ..web import render
from .attention import fresh_budget_offer, site_offer

__all__ = ["MAX_BUILDINGS", "SLOW_FOR_S", "router"]

router = APIRouter()

MAX_BUILDINGS = 24
"""Jobs drawn as buildings: the one being worked on, then those waiting on the member,
ready, applied and queued, newest first."""

SLOW_FOR_S = 30.0
"""How long the slower parts of the state (turns, schedules, switch, mail counts) are
reused, so a page polling every second during a run does not load the engine."""

_S = LifecycleState
_KIND: dict[LifecycleState, str] = {
    _S.SCREENED_ELIGIBLE: "queued",
    _S.PREPARED: "ready",
    _S.SUBMITTED: "applied",
    _S.SUBMITTED_UNPLANNED: "applied",
    _S.UNKNOWN: "check",
    _S.ACKNOWLEDGED: "applied",
    _S.VIEWED: "applied",
    _S.ASSESSMENT: "progress",
    _S.INTERVIEW: "progress",
    _S.OFFER: "offer",
}
"""How each job state is drawn; states not listed (found, skipped, closed, rejected,
...) are not drawn."""
_ORDER = ("working", "parked", "check", "offer", "progress", "ready", "applied", "queued")

_STAGES: dict[str, str] = {
    "plan": "Planning the next step",
    "posting_check": "Checking the job is still open",
    "load_inputs": "Loading your profile",
    "jd_extract": "Reading the job description",
    "ats_render": "Making the resume PDF",
    "mark_prepared": "Resume ready",
    "apply": "Applying on the company's site",
    "record": "Recording the result",
    "park": "Stopping here: this one needs you",
    "retry": "Will try again later",
    "run_log": "Writing the run report",
}
_ACTIONS: dict[str, str] = {
    "goto": "Opening {host}",
    "observe": "Reading the page",
    "extract": "Reading the page",
    "click": "Clicking",
    "type": "Typing an answer",
    "select": "Choosing an option",
    "choose": "Choosing an option",
    "check": "Ticking a box",
    "uncheck": "Unticking a box",
    "upload": "Uploading the resume",
    "fill_credential": "Signing in",
    "fill_otp": "Entering the one-time code",
    "submit_application": "Submitting the application",
    "handoff": "Waiting for you to solve a check",
    "wall": "Hit a wall",
    "refused": "Stopped a step that was not allowed",
}
_DONE: dict[str, str] = {
    "submitted": "Applied!",
    "submitted_unplanned": "Applied!",
    "ready": "Ready: waiting for your go-ahead",
    "parked": "Parked: this one needs you",
    "closed": "The job has closed",
    "skipped": "Skipped",
    "unknown": "Not sure it went out: please check",
    "failed": "Something failed; will retry",
    "stopped": "Stopped",
    "deferred": "Will try again later",
}
_MAIL: dict[str, str] = {
    "offer": "Mail: an offer!",
    "interview": "Mail: an interview invite!",
    "assessment": "Mail: an assessment to take",
    "rejection": "Mail: a rejection",
    "acknowledgement": "Mail: application received",
    "application_viewed": "Mail: application viewed",
    "action_needed": "Mail: something to do",
    "recruiter_message": "Mail: a recruiter wrote",
    "positive_reply": "Mail: a positive reply",
    "otp": "Mail: a verification code",
    "job_alert": "Mail: a job alert",
}
_ROUND = re.compile(r"^ats_round_(\d{1,2})$")


def _label(event: LiveEvent) -> str:
    """The plain-language line for ``event`` (fixed text; only a host is filled in)."""
    if event.kind == "mail":
        return _MAIL.get(event.name, "New mail")
    if event.kind == "found":
        return "Found a new job"
    if event.kind == "done":
        return _DONE.get(event.status, "Finished")
    if event.kind == "stage":
        found = _ROUND.match(event.name)
        if found is not None:
            base = f"Tailoring the resume (round {found.group(1)})"
            if event.status == "ok" and event.score is not None:
                return f"{base}: ATS score {round(event.score)}%"
            return base
        return _STAGES.get(event.name, "Working")
    text = _ACTIONS.get(event.name, "Working on the page")
    return text.format(host=event.host or "the site")


def _event(event: LiveEvent, companies: dict[str, str]) -> dict[str, object]:
    return {
        "seq": event.seq,
        "at": event.at.isoformat(),
        "job": event.opportunity_id,
        "company": companies.get(event.opportunity_id, ""),
        "kind": event.kind,
        "name": event.name,
        "status": event.status,
        "host": event.host,
        "score": event.score,
        "label": _label(event),
    }


def _kind(opportunity: Opportunity, active: str | None) -> str | None:
    if opportunity.id == active:
        return "working"
    if opportunity.parked is not None:
        return "parked"
    return _KIND.get(opportunity.state)


def _question(opportunity: Opportunity) -> str:
    parked = opportunity.parked
    if parked is None or parked.reason is not ParkReason.NEEDS_ANSWER:
        return ""
    return (needs_answer_question(parked.detail) or "")[:300]


def _building(
    opportunity: Opportunity, kind: str, turns: dict[str, tuple[float, float | None]]
) -> dict[str, object]:
    offer = site_offer(opportunity)
    used = turns.get(opportunity.id)
    return {
        "id": opportunity.id,
        "company": opportunity.posting.company[:80],
        "title": opportunity.posting.title[:120],
        "kind": kind,
        "state": opportunity.state.value,
        "park": opportunity.parked.reason.value if opportunity.parked is not None else "",
        "question": _question(opportunity),
        "offer": offer[0] if offer is not None else "",
        "fresh_budget": fresh_budget_offer(opportunity),
        "turns": [used[0], used[1]] if used is not None else None,
    }


def _buildings(
    opportunities: Sequence[Opportunity],
    active: str | None,
    turns: dict[str, tuple[float, float | None]],
) -> list[dict[str, object]]:
    drawn = [(o, k) for o in opportunities if (k := _kind(o, active)) is not None]
    drawn.sort(key=lambda pair: _ORDER.index(pair[1]))  # stable: newest first in each kind
    return [_building(o, kind, turns) for o, kind in drawn[:MAX_BUILDINGS]]


@dataclass(slots=True)
class _Slow:
    """The slower parts of the state, reused for :data:`SLOW_FOR_S`."""

    turns: dict[str, tuple[float, float | None]] = field(
        default_factory=dict[str, tuple[float, float | None]]
    )
    world: dict[str, object] = field(default_factory=dict[str, object])


async def _slow_parts(request: Request, deps: ConsoleDeps, member: str) -> _Slow:
    state = request.app.state
    cache: dict[str, tuple[float, _Slow]] | None = getattr(state, "live_slow", None)
    if cache is None:
        cache = {}
        state.live_slow = cache
    now = time.monotonic()
    hit = cache.get(member)
    if hit is not None and now - hit[0] < SLOW_FOR_S:
        return hit[1]
    slow = await _read_slow(deps, member, utc_now())
    cache[member] = (now, slow)
    return slow


async def _read_slow(deps: ConsoleDeps, member: str, moment: datetime) -> _Slow:
    slow = _Slow()
    if deps.budgets is not None:
        for status in await deps.budgets.budget_status(member):
            if status.kind is BudgetKind.LLM_TURNS_PER_APPLICATION and status.subject:
                slow.turns[status.subject] = (status.used, status.limit)
    config = await deps.configs.load(member)
    world: dict[str, object] = {
        "killed": await deps.policy.kill_switch.is_engaged(member),
        "paused": await deps.policy.paused_reason(member, ModuleName.APPLY) is not None,
        "next_runs": {},
        "models": {},
        "mail_today": None,
    }
    if config is not None:
        world["next_runs"] = next_runs(config, moment)
        tiers = config.budgets.model_for_tier
        world["models"] = {
            "apply": tiers.get(ModelTier.STANDARD, ""),
            "strong": tiers.get(ModelTier.STRONG, ""),
        }
    if deps.mail_counts is not None:
        zone = member_zone(config) if config is not None else None
        local = moment.astimezone(zone) if zone is not None else moment
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        world["mail_today"] = await deps.mail_counts.counts_since(member, midnight)
    slow.world = world
    return slow


@router.get("/live")
async def live_page(request: Request, principal: CurrentUser) -> Response:
    """The 3D live view (static page; it polls :func:`live_state`)."""
    return render(request, "live.html", {}, principal=principal)


@router.get("/live/state")
async def live_state(request: Request, principal: CurrentUser, after: int = 0) -> Response:
    """The member's jobs and the engine's newest steps (see the module docstring)."""
    deps = get_console(request).deps
    member = principal.member_id
    board = deps.live
    every = list(board.events(member)) if board is not None else []
    if every and after > every[-1].seq:
        after = 0  # a cursor from before an engine restart: start again
    events = [e for e in every if e.seq > max(0, after)]
    active = board.active(member) if board is not None else None
    opportunities = await deps.store.list_for_member(member, limit=400)
    companies = {o.id: o.posting.company[:80] for o in opportunities}
    slow = await _slow_parts(request, deps, member)
    buildings = _buildings(opportunities, active, slow.turns)
    counts = {
        "applied": sum(
            1 for o in opportunities if _KIND.get(o.state) in {"applied", "progress", "offer"}
        ),
        "needs_you": sum(1 for o in opportunities if o.parked is not None),
        "queued": sum(1 for o in opportunities if o.state in {_S.SCREENED_ELIGIBLE, _S.PREPARED}),
        "found": len(opportunities),
    }
    return JSONResponse(
        {
            "active": active,
            "buildings": buildings,
            "events": [_event(e, companies) for e in events[-60:]],
            "seq": events[-1].seq if events else max(0, after),
            "counts": counts,
            "live": board is not None,
            "epoch": board.epoch if board is not None else "",
            "world": slow.world,
        },
        headers={"Cache-Control": "no-store"},
    )
