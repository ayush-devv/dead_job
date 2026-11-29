"""The job-mail monitor: fetch -> dedupe -> classify -> match -> InboxEvent -> lifecycle
(E1, E2, E3, E5, M4, H7).

One :meth:`JobMailMonitor.run` per schedule tick (``schedules.mail_monitor``). It stops
at once when the kill switch is on or the ``monitor`` module is paused (H7), reads mail
read-only (M4), never stores OTP mail, job alerts or marketing, masks code-like tokens
in stored snippets (SEC1) and deduplicates by Message-ID, so an outage only delays
events (no data loss, no duplicates).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime, tzinfo
from typing import Protocol, runtime_checkable

from pydantic import Field

from snoozehire.contracts._base import ContractModel, MemberId
from snoozehire.contracts.connectors import InboxChannel, InboxEvent, MailConnector
from snoozehire.contracts.driver import Usage
from snoozehire.contracts.errors import KillSwitchEngaged, ModulePaused
from snoozehire.contracts.jobs import LifecycleEvent, Opportunity, OpportunityStore
from snoozehire.contracts.policy import ModuleName, PolicyService

from .actions import extract_action_items
from .classifier import Classified, MailClassifier
from .filters import build_job_mail_filter, is_linkedin
from .lifecycle import DEFAULT_RULES, LifecycleRules, apply_event, suggested_state
from .matching import MATCHABLE_STATES, extract_companies, match_opportunity
from .otp import redact_codes
from .parse import address_domain

__all__ = [
    "SNIPPET_CHARS",
    "InMemoryInboxEventSink",
    "InboxEventSink",
    "JobMailMonitor",
    "MonitorReport",
]

SNIPPET_CHARS = 240


@runtime_checkable
class InboxEventSink(Protocol):
    """Where inbox events are kept, deduplicated by ``external_id`` (E3, E4).

    Core should back this with the store (see the contract change request); the
    LinkedIn inbox reader can share it.
    """

    async def seen(self, member_id: MemberId, external_id: str) -> bool:
        """True when an event with ``external_id`` exists for ``member_id``."""
        ...

    async def add(self, event: InboxEvent) -> InboxEvent:
        """Store ``event`` (idempotent on ``external_id``) and return it."""
        ...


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
    ) -> None:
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

    async def _candidates(self, member_id: MemberId) -> list[Opportunity]:
        out: list[Opportunity] = []
        offset = 0
        while True:
            page = await self._store.list_for_member(
                member_id, states=MATCHABLE_STATES, limit=500, offset=offset
            )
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
        candidates = await self._candidates(member_id)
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
            await self._record(member_id, item, candidates, report)
        return report

    async def _record(
        self,
        member_id: MemberId,
        item: Classified,
        candidates: Sequence[Opportunity],
        report: MonitorReport,
    ) -> None:
        message = item.message
        opportunity = match_opportunity(message, extract_companies(message), candidates)
        opp_id = opportunity.id if opportunity else None
        actions = [
            a.model_copy(update={"opportunity_id": opp_id})
            for a in extract_action_items(message, item.classification, zone=self._zone)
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
            subject=redact_codes(message.subject)[:300],
            snippet=redact_codes(" ".join(message.text.split()))[:SNIPPET_CHARS],
            received_at=message.received_at,
            classification=item.classification,
            confidence=item.confidence,
            opportunity_id=opp_id,
            suggested_state=suggested_state(item.classification),
            action_items=actions,
        )
        stored = await self._sink.add(event)
        report.events.append(stored)
        if opp_id is None:
            return
        current = await self._store.get(member_id, opp_id)  # an earlier mail may have moved it
        moved = await apply_event(self._store, stored, current, self._rules)
        if moved is not None:
            report.transitions.append(moved)
