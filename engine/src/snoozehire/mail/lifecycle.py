"""Lifecycle updates from job mail (E2, E3, R3).

A classified email suggests a state (an acknowledgement -> ``acknowledged``, an interview
invitation -> ``interview``, ...). The opportunity moves only when:

* :func:`~snoozehire.contracts.jobs.can_transition` allows it (the store checks again),
* it moves *forward* (a late acknowledgement never undoes an interview),
* the classification is confident enough, with a stricter bar for the terminal
  ``rejected`` state,
* the opportunity is not at ``offer`` (only the member decides what happens next).

:func:`mark_ghosted` moves applications with no signal for ``ghosted_after_days``
(default 21, E2) to ``ghosted``.

An unconfirmed submit (``unknown``, BF2) that a job email about it shows went out (an
acknowledgement, a rejection, an interview...) is confirmed first by
:func:`confirm_submit`, as the member's "it went out" does: the submit key is finished
as done (R1), the job moves to ``submitted`` and its re-check park is cleared.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.contracts.connectors import InboxEvent, MessageClass
from snoozehire.contracts.errors import InvalidTransition
from snoozehire.contracts.jobs import (
    LifecycleEvent,
    LifecycleState,
    Opportunity,
    OpportunityStore,
    ParkReason,
    can_transition,
)
from snoozehire.contracts.policy import (
    AuditEvent,
    AuditSink,
    BudgetCharge,
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    PolicyService,
    SideEffectKind,
    SideEffectOutcome,
    SideEffectRequest,
)

__all__ = [
    "DEFAULT_RULES",
    "GHOSTABLE_STATES",
    "LifecycleRules",
    "apply_event",
    "confirm_submit",
    "finish_submit_key",
    "mark_ghosted",
    "settle_confirmed_parks",
    "should_transition",
    "suggested_state",
]

_log = logging.getLogger(__name__)

_S = LifecycleState
_SUGGESTED: dict[MessageClass, LifecycleState] = {
    MessageClass.OFFER: _S.OFFER,
    MessageClass.INTERVIEW: _S.INTERVIEW,
    MessageClass.ASSESSMENT: _S.ASSESSMENT,
    MessageClass.REJECTION: _S.REJECTED,
    MessageClass.ACKNOWLEDGEMENT: _S.ACKNOWLEDGED,
    MessageClass.APPLICATION_VIEWED: _S.VIEWED,
}
_RANK: dict[LifecycleState, int] = {
    _S.UNKNOWN: 0,
    _S.SUBMITTED: 0,
    _S.SUBMITTED_UNPLANNED: 0,
    _S.GHOSTED: 0,
    _S.ACKNOWLEDGED: 1,
    _S.VIEWED: 2,
    _S.ASSESSMENT: 3,
    _S.INTERVIEW: 4,
    _S.OFFER: 5,
}

GHOSTABLE_STATES: frozenset[LifecycleState] = frozenset(
    {_S.SUBMITTED, _S.SUBMITTED_UNPLANNED, _S.ACKNOWLEDGED, _S.VIEWED, _S.ASSESSMENT, _S.INTERVIEW}
)
"""States that turn ``ghosted`` after a long silence (E2)."""

ACTOR = "mail"


@dataclass(frozen=True, slots=True)
class LifecycleRules:
    """Confidence thresholds for automatic moves (``[A]`` tunable)."""

    min_confidence: float = 0.6
    min_confidence_terminal: float = 0.85


DEFAULT_RULES = LifecycleRules()


def suggested_state(classification: MessageClass | None) -> LifecycleState | None:
    """The lifecycle state a message class points to, if any."""
    return _SUGGESTED.get(classification) if classification is not None else None


def should_transition(
    current: LifecycleState,
    target: LifecycleState,
    confidence: float,
    rules: LifecycleRules = DEFAULT_RULES,
) -> bool:
    """True when an email-driven move ``current -> target`` should happen now."""
    if current is _S.OFFER or not can_transition(current, target):
        return False
    if target is _S.REJECTED:
        return confidence >= rules.min_confidence_terminal
    if confidence < rules.min_confidence:
        return False
    return _RANK.get(target, -1) > _RANK.get(current, -1)


async def apply_event(
    store: OpportunityStore,
    event: InboxEvent,
    opportunity: Opportunity | None,
    rules: LifecycleRules = DEFAULT_RULES,
) -> LifecycleEvent | None:
    """Move ``opportunity`` to the event's suggested state if :func:`should_transition`
    allows it; return the recorded event or None."""
    target = event.suggested_state
    if opportunity is None or target is None or event.opportunity_id != opportunity.id:
        return None
    if not should_transition(opportunity.state, target, event.confidence or 0.0, rules):
        return None
    label = event.classification.value if event.classification else "email"
    reason = f"{label} email: {event.subject[:120]}"
    try:
        return await store.transition(
            event.member_id, opportunity.id, target, reason=reason, actor=ACTOR
        )
    except InvalidTransition:
        return None  # the state changed under us; the store refused, nothing to do


async def finish_submit_key(
    policy: PolicyService, opportunity: Opportunity, *, reason: str
) -> None:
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
                reason=reason,
            )
        )
        return
    grant = await policy.authorization_for_key(member, key)
    if grant is not None:
        await policy.complete(grant, SideEffectOutcome.DONE)


_SUBMIT_GRACE = timedelta(minutes=15)
"""How long before the move to ``unknown`` a confirming email may have been received:
the move is recorded after the press and the wait for a confirmation page."""


async def _audit(audit: AuditSink | None, event: AuditEvent) -> None:
    if audit is None:
        return
    try:
        await audit.record(event)
    except Exception:
        _log.warning("could not audit %s for %s", event.action, event.target, exc_info=True)


async def confirm_submit(
    store: OpportunityStore,
    policy: PolicyService,
    event: InboxEvent,
    opportunity: Opportunity | None,
    rules: LifecycleRules = DEFAULT_RULES,
    *,
    audit: AuditSink | None = None,
) -> LifecycleEvent | None:
    """BF2: an ``unknown`` submit whose job email (acknowledgement, rejection, interview,
    ...) shows it went out, as confident as :func:`should_transition` asks for that
    move, is confirmed: its submit key finished as done (R1), the job moved to
    ``submitted`` (``applied_at`` set) and its re-check park cleared, audited. Only an
    email received after the submit (within :data:`_SUBMIT_GRACE`): an older one is
    about an earlier application, not this press. Returns the move, or None."""
    target = event.suggested_state
    if (
        opportunity is None
        or target is None
        or opportunity.state is not LifecycleState.UNKNOWN
        or event.opportunity_id != opportunity.id
        or not should_transition(opportunity.state, target, event.confidence or 0.0, rules)
    ):
        return None
    history = await store.history(opportunity.member_id, opportunity.id)
    since = max((e.at for e in history if e.to_state is LifecycleState.UNKNOWN), default=None)
    if since is not None and event.received_at < since - _SUBMIT_GRACE:
        return None
    label = event.classification.value if event.classification else "email"
    reason = f"a {label} email shows the application went out: {event.subject[:120]}"
    member = opportunity.member_id
    await finish_submit_key(policy, opportunity, reason=reason)
    try:
        moved = await store.transition(
            member, opportunity.id, LifecycleState.SUBMITTED, reason=reason, actor=ACTOR
        )
    except InvalidTransition:
        return None
    if opportunity.is_parked:
        await store.unpark(member, opportunity.id, resolution="submit confirmed by email")
    await _audit(
        audit,
        AuditEvent(
            member_id=member,
            actor=ACTOR,
            action="mail.submit_confirmed",
            target=opportunity.id,
            outcome=LifecycleState.SUBMITTED.value,
            reason=reason[:500],
            details={"inbox_event": event.external_id[:200], "classification": label},
        ),
    )
    return moved


_MAIL_STATES = frozenset(_SUGGESTED.values())


async def settle_confirmed_parks(
    store: OpportunityStore,
    policy: PolicyService,
    opportunities: Sequence[Opportunity],
    *,
    audit: AuditSink | None = None,
) -> list[OpportunityId]:
    """Clear the BF2 re-check park of jobs a job email already moved past ``unknown``
    (seen live: an acknowledgement moved an unconfirmed submit to ``acknowledged`` but
    left it parked for a re-check and its submit key uncertain): the key is finished as
    done (R1) and the park cleared, audited. Returns the jobs settled."""
    settled: list[OpportunityId] = []
    for opp in opportunities:
        info = opp.parked
        if opp.state not in _MAIL_STATES or info is None:
            continue
        if info.reason is not ParkReason.UNCONFIRMED_SUBMIT:
            continue
        reason = f"a job email already moved it to {opp.state.value}: the submit went out"
        await finish_submit_key(policy, opp, reason=reason)
        await store.unpark(opp.member_id, opp.id, resolution="submit confirmed by email")
        await _audit(
            audit,
            AuditEvent(
                member_id=opp.member_id,
                actor=ACTOR,
                action="mail.submit_confirmed",
                target=opp.id,
                outcome=opp.state.value,
                reason=reason,
            ),
        )
        settled.append(opp.id)
    return settled


async def mark_ghosted(
    store: OpportunityStore,
    member_id: MemberId,
    *,
    now: datetime,
    after_days: int = 21,
    last_signals: Mapping[OpportunityId, datetime] | None = None,
    page_size: int = 200,
) -> list[LifecycleEvent]:
    """Move applications silent for ``after_days`` to ``ghosted`` (E2)."""
    cutoff = now - timedelta(days=after_days)
    signals = last_signals or {}
    silent: list[Opportunity] = []
    offset = 0
    while True:  # collect first: moving rows while paging would shift the offsets
        page = await store.list_for_member(
            member_id, states=GHOSTABLE_STATES, limit=page_size, offset=offset
        )
        for opp in page:
            moments = [m for m in (signals.get(opp.id), opp.last_signal_at, opp.applied_at) if m]
            last = max(moments) if moments else opp.updated_at
            if last < cutoff and can_transition(opp.state, _S.GHOSTED):
                silent.append(opp)
        if len(page) < page_size:
            break
        offset += page_size
    return [
        await store.transition(
            member_id, opp.id, _S.GHOSTED, reason=f"no reply for {after_days} days", actor=ACTOR
        )
        for opp in silent
    ]
