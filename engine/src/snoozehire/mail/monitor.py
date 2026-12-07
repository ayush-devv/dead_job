"""The job-mail monitor: fetch -> dedupe -> classify -> match -> InboxEvent -> lifecycle
(E1, E2, E3, E5, M4, H7).

One :meth:`JobMailMonitor.run` per schedule tick (``schedules.mail_monitor``). It stops
at once when the kill switch is on or the ``monitor`` module is paused (H7), reads mail
read-only (M4), never stores OTP mail, job alerts or marketing, masks code-like tokens
in stored snippets (SEC1) and deduplicates by Message-ID, so an outage only delays
events (no data loss, no duplicates).

Mail is weighed against the member's own jobs (any state): bulk mail (a mailing list,
not an ATS or LinkedIn) about none of them is marketing and is kept as ``other`` unless
it is an offer, interview, assessment or a recruiter writing; and "action needed" is
only kept for a job of the member's, or from an ATS or LinkedIn, so a course's "confirm
your application" never becomes a to-do or an alert.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime, tzinfo

from pydantic import Field

from snoozehire.contracts._base import ContractModel, MemberId
from snoozehire.contracts.connectors import (
    InboxChannel,
    InboxEvent,
    InboxEventStore,
    MailConnector,
    MessageClass,
)
from snoozehire.contracts.driver import Usage
from snoozehire.contracts.errors import KillSwitchEngaged, ModulePaused
from snoozehire.contracts.jobs import (
    LifecycleEvent,
    LifecycleState,
    Opportunity,
    OpportunityStore,
)
from snoozehire.contracts.policy import AuditSink, ModuleName, PolicyService

from .actions import extract_action_items
from .classifier import Classified, MailClassifier
from .filters import build_job_mail_filter, is_linkedin
from .lifecycle import (
    DEFAULT_RULES,
    LifecycleRules,
    apply_event,
    confirm_submit,
    settle_confirmed_parks,
    suggested_state,
)
from .matching import MATCHABLE_STATES, extract_companies, match_opportunity, relates_to
from .otp import readable_snippet, scrub_text
from .parse import address_domain
from .rules import HIGH_RECALL_CLASSES, from_ats_or_linkedin

__all__ = [
    "SNIPPET_CHARS",
    "InMemoryInboxEventSink",
    "InboxEventSink",
    "JobMailMonitor",
    "MonitorReport",
]

_log = logging.getLogger(__name__)

SNIPPET_CHARS = 400
"""The start of a mail kept with its event and shown in the member's alert."""

_BULK_KEPT: frozenset[MessageClass] = HIGH_RECALL_CLASSES | {MessageClass.RECRUITER_MESSAGE}
"""Labels bulk mail keeps even when it is about none of the member's jobs: an offer,
interview or assessment (QA3 recall) or a recruiter can come through a mailing tool."""


def _weighed(item: Classified, *, mine: bool) -> MessageClass:
    """The label an event keeps once weighed against the member's jobs. Mail about none
    of them is stored as ``other`` (no alert, no lifecycle move) when it is bulk mail
    with a lesser label (marketing: a course, a newsletter, a shop) or an "action
    needed" that no ATS or LinkedIn sent (a to-do for a job the member never went for).
    It is still stored, so it is never classified again on the next tick."""
    label = item.classification
    if mine:
        return label
    if item.rule.bulk and label not in _BULK_KEPT:
        return MessageClass.OTHER
    if label is MessageClass.ACTION_NEEDED and not from_ats_or_linkedin(item.message):
        return MessageClass.OTHER
    return label


InboxEventSink = InboxEventStore
"""Where inbox events are kept, deduplicated by ``external_id`` (E3, E4). An alias of
:class:`snoozehire.contracts.connectors.InboxEventStore`, which the LinkedIn inbox
reader shares; the durable version belongs in the core store."""


class InMemoryInboxEventSink:
    """An :class:`InboxEventSink` in a dict (tests, dry runs)."""

    def __init__(self) -> None:
        self.events: dict[tuple[str, str], InboxEvent] = {}

    async def seen(self, member_id: MemberId, external_id: str) -> bool:
        """True when stored."""
        return (member_id, external_id) in self.events

    async def add(self, event: InboxEvent) -> InboxEvent:
        """Store once; a second add returns the first event."""
        key = (event.member_id, event.external_id)
        return self.events.setdefault(key, event)


class MonitorReport(ContractModel):
    """What one monitor run did (H5 run report)."""

    member_id: MemberId
    fetched: int = 0
    duplicates: int = 0
    skipped: int = Field(default=0, description="OTP mail, job alerts and marketing.")
    events: list[InboxEvent] = Field(default_factory=list[InboxEvent])
    transitions: list[LifecycleEvent] = Field(default_factory=list[LifecycleEvent])
    usage: Usage = Field(default_factory=Usage)
    model_steps: int = 0
    model_failures: int = 0


class JobMailMonitor:
    """Turns a member's job mail into inbox events and lifecycle moves."""

    def __init__(
        self,
        connector: MailConnector,
        store: OpportunityStore,
        sink: InboxEventSink,
        policy: PolicyService,
        classifier: MailClassifier | None = None,
        *,
        rules: LifecycleRules = DEFAULT_RULES,
        zone: tzinfo | None = None,
        max_messages: int = 200,
        audit: AuditSink | None = None,
    ) -> None:
        self._audit = audit
        """Where a submit confirmed by email is audited (BF2, R1)."""
        self._connector = connector
        self._store = store
        self._sink = sink
        self._policy = policy
        self._classifier = classifier or MailClassifier()
        self._rules = rules
        self._zone = zone
        self._max_messages = max_messages

    async def _guard(self, member_id: MemberId) -> None:
        """Stop immediately on the kill switch or a monitor pause (H7)."""
        if await self._policy.kill_switch.is_engaged(member_id):
            raise KillSwitchEngaged("mail monitor stopped")
        reason = await self._policy.paused_reason(member_id, ModuleName.MONITOR)
        if reason is not None:
            raise ModulePaused(ModuleName.MONITOR.value, reason.value)

    async def _known(self, member_id: MemberId) -> list[Opportunity]:
        """All of the member's opportunities, in any state."""
        out: list[Opportunity] = []
        offset = 0
        while True:
            page = await self._store.list_for_member(member_id, limit=500, offset=offset)
            out.extend(page)
            if len(page) < 500:
                return out
            offset += 500

    async def run(
        self,
        member_id: MemberId,
        *,
        since: datetime,
        extra_domains: Sequence[str] = (),
        extra_addresses: Sequence[str] = (),
    ) -> MonitorReport:
        """One monitor pass over mail received since ``since``."""
        await self._guard(member_id)
        known = await self._known(member_id)
        candidates = [o for o in known if o.state in MATCHABLE_STATES]
        mail_filter = build_job_mail_filter(
            since,
            candidates,
            extra_domains=extra_domains,
            extra_addresses=extra_addresses,
            max_messages=self._max_messages,
        )
        messages = await self._connector.fetch_job_mail(mail_filter)
        report = MonitorReport(member_id=member_id, fetched=len(messages))
        seen = await asyncio.gather(*(self._sink.seen(member_id, m.message_id) for m in messages))
        fresh = [m for m, dup in zip(messages, seen, strict=True) if not dup]
        report.duplicates = len(messages) - len(fresh)
        run = await self._classifier.classify(member_id, fresh)
        report.usage, report.model_steps, report.model_failures = (
            run.usage,
            run.model_steps,
            run.model_failures,
        )
        await self._guard(member_id)  # the model step can take a while
        for item in run.items:
            if item.noise:
                report.skipped += 1
                continue
            companies = extract_companies(item.message)
            opportunity = match_opportunity(item.message, companies, candidates)
            mine = opportunity is not None or relates_to(item.message, companies, known)
            await self._record(member_id, item, opportunity, report, mine=mine)
        try:
            await settle_confirmed_parks(self._store, self._policy, known, audit=self._audit)
        except Exception:
            _log.warning("could not settle the submits mail already confirmed", exc_info=True)
        return report

    async def _record(
        self,
        member_id: MemberId,
        item: Classified,
        opportunity: Opportunity | None,
        report: MonitorReport,
        *,
        mine: bool,
    ) -> None:
        message = item.message
        classification = _weighed(item, mine=mine)
        opp_id = opportunity.id if opportunity else None
        actions = [
            a.model_copy(update={"opportunity_id": opp_id})
            for a in extract_action_items(message, classification, zone=self._zone)
        ]
        channel = (
            InboxChannel.LINKEDIN_NOTIFICATION
            if is_linkedin(address_domain(message.from_address))
            else InboxChannel.EMAIL
        )
        event = InboxEvent(
            member_id=member_id,
            channel=channel,
            external_id=message.message_id,
            thread_id=message.thread_id,
            sender=message.from_address,
            subject=scrub_text(message.subject)[:300],
            snippet=readable_snippet(message.text, SNIPPET_CHARS),
            received_at=message.received_at,
            classification=classification,
            confidence=item.confidence,
            opportunity_id=opp_id,
            suggested_state=suggested_state(classification),
            action_items=actions,
        )
        stored = await self._sink.add(event)
        report.events.append(stored)
        if opp_id is None:
            return
        current = await self._store.get(member_id, opp_id)  # an earlier mail may have moved it
        if current is not None and current.state is LifecycleState.UNKNOWN:
            # BF2, R1: an unconfirmed submit moves on only once this email confirms it.
            try:
                submitted = await confirm_submit(
                    self._store, self._policy, stored, current, self._rules, audit=self._audit
                )
            except Exception:
                _log.warning("could not confirm the submit of %s by email", opp_id, exc_info=True)
                return
            if submitted is None:
                return
            report.transitions.append(submitted)
            current = await self._store.get(member_id, opp_id)
        moved = await apply_event(self._store, stored, current, self._rules)
        if moved is not None:
            report.transitions.append(moved)
