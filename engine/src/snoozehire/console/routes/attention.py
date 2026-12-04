"""Needs attention: parked jobs, unconfirmed submits and alerts, with resolve actions
(E2, E6, H9, R1, ADR-0008 "always on").

Resolve actions:

* ``resume``: the member fixed the cause (signed in, answered, approved). The job is
  unparked and handed to the spine to continue from the step it stopped at (H9). Refused
  while the kill switch is engaged.
* ``skip``: give up on the job (``screened_skipped``, or ``withdrawn`` after a submit).
* ``confirm_submitted``: for an ``unknown`` submit (BF2), the member checked the portal
  and the application did go out, so it becomes ``submitted`` and is never retried (R1).
  The submit key is finished as ``done`` (or consumed, when no grant holds it).
* ``not_submitted``: for an ``unknown`` submit, the member checked and nothing went out.
  The grant is completed as ``not_performed``, which releases the key and refunds the
  daily cap, and the job goes back to ``prepared`` so a later run applies again. Refused
  when the engine itself recorded a confirmation for the key.

Every action looks the opportunity up with the signed-in member's ID, so another
member's ID in the URL is simply "not found" (TM2).
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from snoozehire.adapters.base import needs_answer_question
from snoozehire.contracts.errors import InvalidTransition, NotFound
from snoozehire.contracts.jobs import LifecycleState, Opportunity, ParkReason, can_transition
from snoozehire.contracts.policy import (
    BudgetCharge,
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    PolicyService,
    SideEffectKind,
    SideEffectOutcome,
    SideEffectRequest,
)
from snoozehire.notify.log import CONSOLE_CHANNEL
from snoozehire.spine.approvals import approvable_domain, approval_site
from snoozehire.spine.todo import build_todo

from ..audit import audit
from ..auth import CurrentUser, Principal, verify_csrf
from ..context import get_console
from ..web import action_reply, flash, form_str, is_htmx, render, see_other, wants_json

__all__ = ["ResolveAction", "fresh_budget_offer", "router", "site_offer", "waiting_questions"]

router = APIRouter(dependencies=[Depends(verify_csrf)])

_S = LifecycleState


class ResolveAction(StrEnum):
    """What the member chose for a parked or unconfirmed job."""

    RESUME = "resume"
    RETRY = "retry"
    ALLOW_SITE = "allow_site"
    FRESH_BUDGET = "fresh_budget"
    SKIP = "skip"
    CONFIRM_SUBMITTED = "confirm_submitted"
    NOT_SUBMITTED = "not_submitted"


def fresh_budget_offer(opportunity: Opportunity) -> bool:
    """True for a job parked because its AI budget ran out (T7): the member may give it
    a fresh one and let it try again."""
    parked = opportunity.parked
    if parked is None:
        return False
    if parked.reason is ParkReason.BUDGET_EXCEEDED:
        return True
    return parked.reason is ParkReason.STUCK and "budget" in parked.detail.casefold()


def site_offer(opportunity: Opportunity) -> tuple[str, str] | None:
    """``(domain, employer site)`` a ``site_not_allowed`` park lets the member allow: the
    host the browser refused (``ParkInfo.host``, never park text), widened as
    :func:`~snoozehire.spine.approvals.approvable_domain` says; None otherwise."""
    parked = opportunity.parked
    if parked is None or parked.reason is not ParkReason.SITE_NOT_ALLOWED or not parked.host:
        return None
    domain = approvable_domain(parked.host)
    site = approval_site(opportunity.posting.apply_route.url or "")
    if domain is None or site is None:
        return None
    return domain, site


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
    offers: dict[str, tuple[str, str]] = {}
    if deps.site_approvals is not None:
        offers = {o.id: offer for o in parked if (offer := site_offer(o)) is not None}
    skipped = await deps.waiting.waiting(member) if deps.waiting is not None else []
    return render(
        request,
        "attention.html",
        {
            "items": [*parked, *unknown],
            "alerts": alerts,
            "site_offers": offers,
            "fresh_budget": {o.id for o in parked if fresh_budget_offer(o)},
            "questions": waiting_questions(parked, skipped),
            # The daily 5-minute to-do (the morning notification), shown first.
            "todo": build_todo(member, parked, unknown),
        },
        principal=principal,
    )


def waiting_questions(
    parked: Sequence[Opportunity], skipped: Sequence[tuple[str, str]] = ()
) -> list[tuple[str, list[str]]]:
    """ON8, ask once: each question parked jobs wait on, with the jobs (company: title)
    that need it, plus each question a site asked after an application went out and
    no saved answer covered (``skipped``: question and where), most-waited first. One
    answer continues all the jobs and is saved for the next ones."""
    groups: dict[str, list[str]] = {}
    for opp in parked:
        info = opp.parked
        if info is None or info.reason is not ParkReason.NEEDS_ANSWER:
            continue
        question = needs_answer_question(info.detail)
        if question:
            groups.setdefault(question, []).append(f"{opp.posting.company}: {opp.posting.title}")
    for question, where in skipped:
        groups.setdefault(question, []).append(f"{where} (skipped there, sent without it)")
    return sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))


@router.post("/attention/answer")
async def answer_everywhere(request: Request, principal: CurrentUser) -> Response:
    """Answer one question once (it is saved for next time, ON8) and continue every
    parked job waiting on it."""
    deps = get_console(request).deps
    member = principal.member_id
    form = await request.form()
    question = form_str(form, "question", limit=2000)
    answer = form_str(form, "answer", limit=2000)
    if not question or not answer:
        return _respond(request, "Write the answer first.", ok=False)
    parked = await deps.store.list_for_member(member, parked=True, limit=500)
    waiting = [
        o
        for o in parked
        if o.parked is not None
        and o.parked.reason is ParkReason.NEEDS_ANSWER
        and needs_answer_question(o.parked.detail) == question
    ]
    saved = (
        await deps.waiting.answer(member, question, answer) if deps.waiting is not None else False
    )
    if not waiting:
        if saved:
            await audit(request, principal, "console.attention.answer_skipped")
            return _respond(request, "Saved your answer for the next jobs that ask it.", ok=True)
        return _respond(request, "No job is waiting on that question any more.", ok=False)
    resumed = 0
    try:
        for opp in waiting:
            await _resume(request, principal, opp, "answered once for every job", answer)
            resumed += 1
    except _Refused as exc:
        return _respond(request, f"{exc.message} ({resumed} job(s) continued)", ok=False)
    await audit(request, principal, "console.attention.answer_all", details={"jobs": resumed})
    return _respond(request, f"Saved your answer and continued {resumed} job(s).", ok=True)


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
    if action is ResolveAction.ALLOW_SITE:
        offer = site_offer(opportunity)
        book = deps.site_approvals
        host = opportunity.parked.host if opportunity.parked is not None else None
        if offer is None or book is None or not host:
            msg = "There is no site to allow for that job."
            raise _Refused(msg)
        if await deps.policy.kill_switch.is_engaged(member):
            msg = "The kill switch is on. Release it on the Run controls page first."
            raise _Refused(msg)
        domain, site = offer
        try:
            await book.approve(member, site, host)
        except ValueError as exc:
            raise _Refused(str(exc)[:200]) from None
        await audit(
            request,
            principal,
            "console.attention.allow_site",
            target=opportunity.id,
            details={"site": site, "domain": domain},
        )
        await _resume(request, principal, opportunity, note or f"allowed {domain} for {site}", "")
        return f"Allowed {domain} for {site} and resumed {label}."
    if action is ResolveAction.FRESH_BUDGET:
        if not fresh_budget_offer(opportunity):
            msg = "That job did not stop on its AI budget."
            raise _Refused(msg)
        if await deps.policy.kill_switch.is_engaged(member):
            msg = "The kill switch is on. Release it on the Run controls page first."
            raise _Refused(msg)
        await deps.policy.reset_application_budget(member, opportunity.id, actor=principal.actor)
        await audit(request, principal, "console.attention.fresh_budget", target=opportunity.id)
        await _resume(request, principal, opportunity, note or "fresh AI budget", "")
        return f"Gave {label} a fresh AI budget and resumed it."
    if action is ResolveAction.RESUME:
        await _resume(request, principal, opportunity, note, answer)
        return f"Resumed {label}."
    if action is ResolveAction.RETRY:
        # A job that waited on a question the engine may answer by now (a fixed bug, an
        # updated profile): run it again; if it still cannot, it asks again.
        await _resume(request, principal, opportunity, note or "try again", "", retry=True)
        return f"Trying {label} again."
    return await _settle(request, principal, opportunity, action, label, note)


async def _resume(
    request: Request,
    principal: Principal,
    opportunity: Opportunity,
    note: str,
    answer: str,
    *,
    retry: bool = False,
) -> None:
    """Unpark the job and hand it back to the spine at the step it stopped at (H9).
    ``retry`` runs a job that waited on a question again without an answer."""
    deps = get_console(request).deps
    member = principal.member_id
    parked = opportunity.parked
    if parked is None:
        msg = "That job is not parked."
        raise _Refused(msg)
    if await deps.policy.kill_switch.is_engaged(member):
        msg = "The kill switch is on. Release it on the Run controls page first."
        raise _Refused(msg)
    if parked.reason is ParkReason.NEEDS_ANSWER and not answer and not retry:
        msg = "This job needs your answer before it can continue."
        raise _Refused(msg)
    await deps.store.unpark(member, opportunity.id, resolution=note or "resolved in console")
    inputs = {k: v for k, v in (("answer", answer), ("note", note)) if v}
    # The controller saves an answer under the parked question (ON8, BF11).
    inputs |= {"reason": parked.reason.value, "detail": parked.detail}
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


async def _settle(
    request: Request,
    principal: Principal,
    opportunity: Opportunity,
    action: ResolveAction,
    label: str,
    note: str,
) -> str:
    """Skip, confirm or deny a submit."""
    deps = get_console(request).deps
    member = principal.member_id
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
        msg = "Only an unconfirmed submit can be confirmed or released."
        raise _Refused(msg)
    if action is ResolveAction.NOT_SUBMITTED:
        await _release_submit_key(deps.policy, opportunity)
        await deps.store.transition(
            member,
            opportunity.id,
            _S.PREPARED,
            reason=f"the member checked: it did not go out{': ' + note if note else ''}",
            actor=principal.actor,
        )
        if opportunity.is_parked:
            await deps.store.unpark(member, opportunity.id, resolution="not submitted")
        await audit(request, principal, "console.attention.not_submitted", target=opportunity.id)
        return f"Released {label}: the next run applies again."
    await _finish_submit_key(deps.policy, opportunity)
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


async def _finish_submit_key(policy: PolicyService, opportunity: Opportunity) -> None:
    """The application went out: finish its grant as ``done`` (R1), or consume the key
    when none holds it (e.g. a crash before the BF2 backstop recorded the submit)."""
    member = opportunity.member_id
    key = IdempotencyKey.for_submit(member, opportunity.id)
    status = await policy.key_status(member, key)
    if status == "done":
        return
    if status is None:
        await policy.record_performed(
            SideEffectRequest(
                kind=SideEffectKind.SUBMIT_APPLICATION,
                member_id=member,
                module=ModuleName.APPLY,
                opportunity_id=opportunity.id,
                idempotency_key=key,
                charges=[BudgetCharge(kind=BudgetKind.APPLICATIONS_PER_DAY)],
                reason="the member confirmed the application went out",
            )
        )
        return
    grant = await policy.authorization_for_key(member, key)
    if grant is not None:
        await policy.complete(grant, SideEffectOutcome.DONE)


async def _release_submit_key(policy: PolicyService, opportunity: Opportunity) -> None:
    """Nothing went out: release the key and refund the caps (``not_performed``)."""
    member = opportunity.member_id
    key = IdempotencyKey.for_submit(member, opportunity.id)
    status = await policy.key_status(member, key)
    if status is None:
        return
    if status == "done":
        msg = "The engine saw a confirmation for this job, so it cannot be released."
        raise _Refused(msg)
    grant = await policy.authorization_for_key(member, key)
    if grant is None:
        msg = "The submit grant for this job was not found; it stays unconfirmed."
        raise _Refused(msg)
    await policy.complete(grant, SideEffectOutcome.NOT_PERFORMED)


def _respond(request: Request, message: str, *, ok: bool) -> Response:
    if wants_json(request):  # the live view's job card
        return action_reply(message, ok=ok)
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
