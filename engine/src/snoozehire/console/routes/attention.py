"""Needs attention: parked jobs, unconfirmed submits and alerts, with resolve actions
(E2, E6, H9, R1, ADR-0008 "always on").

Resolve actions:

* ``resume``: the member fixed the cause (signed in, answered, approved). The job is
  unparked and handed to the spine to continue from the step it stopped at (H9). Refused
  while the kill switch is engaged.
* ``skip``: give up on the job (``screened_skipped``, or ``withdrawn`` after a submit).
* ``confirm_submitted``: for an ``unknown`` submit (BF2), the member checked the portal
  and the application did go out, so it becomes ``submitted`` and is never retried (R1).

Every action looks the opportunity up with the signed-in member's ID, so another
member's ID in the URL is simply "not found" (TM2).
"""

from __future__ import annotations

from enum import StrEnum

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from snoozehire.contracts.errors import InvalidTransition, NotFound
from snoozehire.contracts.jobs import LifecycleState, Opportunity, ParkReason, can_transition
from snoozehire.notify.log import CONSOLE_CHANNEL

from ..audit import audit
from ..auth import CurrentUser, Principal, verify_csrf
from ..context import get_console
from ..web import flash, form_str, is_htmx, render, see_other

__all__ = ["ResolveAction", "router"]

router = APIRouter(dependencies=[Depends(verify_csrf)])

_S = LifecycleState


class ResolveAction(StrEnum):
    """What the member chose for a parked or unconfirmed job."""

    RESUME = "resume"
    SKIP = "skip"
    CONFIRM_SUBMITTED = "confirm_submitted"


class _Refused(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@router.get("/attention")
async def attention_page(request: Request, principal: CurrentUser) -> Response:
    """Parked jobs, unconfirmed submits and console alerts of the member."""
    deps = get_console(request).deps
    member = principal.member_id
    parked = await deps.store.list_for_member(member, parked=True, limit=500)
    unknown = await deps.store.list_for_member(member, states=[_S.UNKNOWN], parked=False, limit=500)
    alerts = await deps.notifications.recent(member, channel=CONSOLE_CHANNEL, limit=50)
    return render(
        request,
        "attention.html",
        {"items": [*parked, *unknown], "alerts": alerts},
        principal=principal,
    )


@router.post("/attention/{opportunity_id}/resolve")
async def resolve(request: Request, principal: CurrentUser, opportunity_id: str) -> Response:
    """Apply one resolve action to one of the member's opportunities."""
    deps = get_console(request).deps
    form = await request.form()
    try:
        action = ResolveAction(form_str(form, "action"))
    except ValueError:
        raise HTTPException(status_code=400, detail="unknown action") from None
    opportunity = await deps.store.get(principal.member_id, opportunity_id[:128])
    if opportunity is None or opportunity.member_id != principal.member_id:
        raise HTTPException(status_code=404)
    note = form_str(form, "note", limit=500)
    answer = form_str(form, "answer", limit=2000)
    try:
        message = await _apply(request, principal, opportunity, action, note, answer)
    except _Refused as exc:
        return _respond(request, exc.message, ok=False)
    except (InvalidTransition, NotFound) as exc:
        return _respond(request, f"Could not do that: {exc.message}", ok=False)
    return _respond(request, message, ok=True)


async def _apply(
    request: Request,
    principal: Principal,
    opportunity: Opportunity,
    action: ResolveAction,
    note: str,
    answer: str,
) -> str:
    deps = get_console(request).deps
    member = principal.member_id
    label = f"{opportunity.posting.company}: {opportunity.posting.title}"
    if action is ResolveAction.RESUME:
        parked = opportunity.parked
        if parked is None:
            msg = "That job is not parked."
            raise _Refused(msg)
        if await deps.policy.kill_switch.is_engaged(member):
            msg = "The kill switch is on. Release it on the Run controls page first."
            raise _Refused(msg)
        if parked.reason is ParkReason.NEEDS_ANSWER and not answer:
            msg = "This job needs your answer before it can continue."
            raise _Refused(msg)
        await deps.store.unpark(member, opportunity.id, resolution=note or "resolved in console")
        inputs = {k: v for k, v in (("answer", answer), ("note", note)) if v}
        try:
            await deps.runner.resume_parked(member, opportunity.id, step=parked.step, inputs=inputs)
        except Exception:
            # The spine did not take the job: park it again so it is not lost (H9).
            await deps.store.park(member, opportunity.id, parked)
            await audit(
                request,
                principal,
                "console.attention.resume",
                target=opportunity.id,
                outcome="failed",
            )
            msg = "Could not hand the job back to the engine; it stays parked. Try again."
            raise _Refused(msg) from None
        await audit(
            request,
            principal,
            "console.attention.resume",
            target=opportunity.id,
            details={"reason": parked.reason.value, "step": parked.step, "answered": bool(answer)},
        )
        return f"Resumed {label}."
    if action is ResolveAction.SKIP:
        if can_transition(opportunity.state, _S.SCREENED_SKIPPED):
            target = _S.SCREENED_SKIPPED
        elif can_transition(opportunity.state, _S.WITHDRAWN):
            target = _S.WITHDRAWN
        else:
            msg = f"A job in state '{opportunity.state.value}' cannot be skipped."
            raise _Refused(msg)
        await deps.store.transition(
            member,
            opportunity.id,
            target,
            reason=f"skipped by the member{': ' + note if note else ''}",
            actor=principal.actor,
        )
        if opportunity.is_parked:
            await deps.store.unpark(member, opportunity.id, resolution="skipped by the member")
        await audit(
            request,
            principal,
            "console.attention.skip",
            target=opportunity.id,
            details={"to_state": target.value},
        )
        return f"Skipped {label}."
    if opportunity.state is not _S.UNKNOWN:
        msg = "Only an unconfirmed submit can be confirmed."
        raise _Refused(msg)
    await deps.store.transition(
        member,
        opportunity.id,
        _S.SUBMITTED,
        reason="the member confirmed the application went out",
        actor=principal.actor,
    )
    if opportunity.is_parked:
        await deps.store.unpark(member, opportunity.id, resolution="submit confirmed")
    await audit(request, principal, "console.attention.confirm_submitted", target=opportunity.id)
    return f"Marked {label} as submitted."


def _respond(request: Request, message: str, *, ok: bool) -> Response:
    if is_htmx(request):
        return render(request, "_attention_done.html", {"message": message, "ok": ok})
    flash(request, message, "ok" if ok else "error")
    return see_other("/attention")


@router.post("/attention/alerts/{record_id}/dismiss")
async def dismiss_alert(request: Request, principal: CurrentUser, record_id: str) -> Response:
    """Hide one console alert of the member."""
    deps = get_console(request).deps
    if not await deps.notifications.dismiss(principal.member_id, record_id[:128]):
        raise HTTPException(status_code=404)
    await audit(request, principal, "console.alert.dismiss", target=record_id[:128])
    if is_htmx(request):
        return Response(status_code=200)
    return see_other("/attention")
