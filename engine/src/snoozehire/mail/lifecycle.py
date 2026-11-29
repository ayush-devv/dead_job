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
"""

from __future__ import annotations

from collections.abc import Mapping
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
    can_transition,
)

__all__ = [
    "DEFAULT_RULES",
    "GHOSTABLE_STATES",
    "LifecycleRules",
    "apply_event",
    "mark_ghosted",
    "should_transition",
    "suggested_state",
]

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
