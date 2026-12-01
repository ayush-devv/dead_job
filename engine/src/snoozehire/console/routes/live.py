"""The live view: the engine at work as a small 3D city (``/live``), and the state it
polls (``/live/state``).

Each of the member's current jobs is a building with the company's name on its sign;
the engine is a character that walks to the job it is working on while the page shows
each step: checking the posting, reading the job, tailoring the resume (with its ATS
score), opening the site, filling the form, entering a code, submitting. The page
polls ``/live/state`` every couple of seconds.

The state holds only the member's own jobs (company, title, state) and the engine's
step and action names from :class:`~snoozehire.live.LiveBoard`, turned into
plain-language labels here. No value the engine typed, no page text and no model output
is ever in it. Company and job names come from postings: the page puts them in with
``textContent`` and on canvas only, never as markup.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from snoozehire.contracts.jobs import LifecycleState, Opportunity
from snoozehire.live import LiveEvent

from ..auth import CurrentUser
from ..context import get_console
from ..web import render

__all__ = ["MAX_BUILDINGS", "router"]

router = APIRouter()

MAX_BUILDINGS = 24
"""Jobs drawn as buildings: the one being worked on, then those waiting on the member,
ready, applied and queued, newest first."""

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
_ROUND = re.compile(r"^ats_round_(\d{1,2})$")


def _label(event: LiveEvent) -> str:
    """The plain-language line for ``event`` (fixed text; only a host is filled in)."""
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


def _buildings(opportunities: Sequence[Opportunity], active: str | None) -> list[dict[str, str]]:
    drawn = [(o, k) for o in opportunities if (k := _kind(o, active)) is not None]
    drawn.sort(key=lambda pair: _ORDER.index(pair[1]))  # stable: newest first in each kind
    return [
        {
            "id": o.id,
            "company": o.posting.company[:80],
            "title": o.posting.title[:120],
            "kind": kind,
            "park": o.parked.reason.value if o.parked is not None else "",
        }
        for o, kind in drawn[:MAX_BUILDINGS]
    ]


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
    buildings = _buildings(opportunities, active)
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
        },
        headers={"Cache-Control": "no-store"},
    )
