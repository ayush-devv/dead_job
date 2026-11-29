"""The LinkedIn inbox monitor (E4, E5, E6, S1, S7).

One check, on the ``linkedin_inbox`` schedule (2-4 times a day, H1):

1. charges one ``inbox_checks_per_day`` unit (S1; refused on the kill switch or a
   pause, H7);
2. reads the messaging page through the budgeted LinkedIn reader (every page counts
   against the shared LinkedIn budget; a warning page pauses every LinkedIn module, S7);
3. skips sponsored rows and threads whose list row is unchanged since the last check
   (**dedup by thread**), and opens at most ``max_threads`` changed threads;
4. extracts messages deterministically, classifies the new incoming ones by rules,
   links them to an opportunity by company, pulls out action items with deadlines,
   and stores one :class:`~snoozehire.contracts.connectors.InboxEvent` per new state of
   a thread (``external_id`` = ``linkedin:<thread>:<digest of the latest message>``);
5. alerts on recruiter DMs, interviews, assessments and offers (E6) and moves the
   opportunity's lifecycle when the move is allowed (E2).

LinkedIn's own notification emails are recognised by
:meth:`LinkedInInboxReader.ingest_notification` as an extra signal (E4).
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from enum import StrEnum

from pydantic import Field

from snoozehire.collector._types import Clock
from snoozehire.collector.linkedin import (
    ActionRefused,
    BudgetedLinkedIn,
    LinkedInSignedOut,
    Pacing,
    PageSource,
)
from snoozehire.contracts._base import ContractModel, utc_now
from snoozehire.contracts.connectors import (
    InboxChannel,
    InboxEvent,
    MailMessage,
    MessageClass,
    Notification,
    NotificationKind,
    Notifier,
    Priority,
)
from snoozehire.contracts.errors import AccountHealthWarning, InvalidTransition
from snoozehire.contracts.jobs import LifecycleState, Opportunity, OpportunityStore, can_transition
from snoozehire.contracts.policy import BudgetCharge, BudgetKind, ModuleName, PolicyService
from snoozehire.outreach.genuineness import companies_match, company_from_headline

from .classify import JOB_CLASSES, classify_dm, extract_action_items
from .parser import (
    ConversationSummary,
    LinkedInThread,
    parse_conversation_list,
    parse_notification_email,
    parse_thread,
)
from .store import InboxStore, ThreadState

__all__ = ["InboxCheckReport", "InboxStatus", "LinkedInInboxReader"]

LINKEDIN_BASE = "https://www.linkedin.com"

_SUGGESTED: dict[MessageClass, LifecycleState] = {
    MessageClass.INTERVIEW: LifecycleState.INTERVIEW,
    MessageClass.ASSESSMENT: LifecycleState.ASSESSMENT,
    MessageClass.OFFER: LifecycleState.OFFER,
    MessageClass.REJECTION: LifecycleState.REJECTED,
}
_NOTIFY: dict[MessageClass, NotificationKind] = {
    MessageClass.RECRUITER_MESSAGE: NotificationKind.RECRUITER_DM,
    MessageClass.INTERVIEW: NotificationKind.INTERVIEW,
    MessageClass.ASSESSMENT: NotificationKind.ASSESSMENT,
    MessageClass.OFFER: NotificationKind.OFFER,
    MessageClass.ACTION_NEEDED: NotificationKind.ACTION_NEEDED,
}


class InboxStatus(StrEnum):
    """How an inbox check ended."""

    OK = "ok"
    REFUSED = "refused"
    BUDGET_EXHAUSTED = "budget_exhausted"
    BLOCKED = "blocked"
    SIGNED_OUT = "signed_out"


class InboxCheckReport(ContractModel):
    """What one inbox check did."""

    status: InboxStatus
    conversations: int = 0
    threads_opened: int = 0
    unchanged: int = 0
    actions_used: int = 0
    events: list[InboxEvent] = Field(default_factory=list[InboxEvent])
    notified: int = 0
    detail: str = ""


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


class LinkedInInboxReader:
    """Reads the member's LinkedIn messaging inbox within the S1 budget."""

    def __init__(
        self,
        *,
        pages: PageSource,
        policy: PolicyService,
        store: InboxStore,
        member_name: str,
        opportunities: OpportunityStore | None = None,
        notifiers: Sequence[Notifier] = (),
        pacing: Pacing | None = None,
        clock: Clock = utc_now,
        timezone: str = "UTC",
        base_url: str = LINKEDIN_BASE,
        allowed_hosts: Sequence[str] = ("linkedin.com",),
        max_threads: int = 10,
        apply_transitions: bool = True,
    ) -> None:
        self._pages = pages
        self._policy = policy
        self._store = store
        self._member_name = member_name
        self._opportunities = opportunities
        self._notifiers = tuple(notifiers)
        self._pacing = pacing
        self._clock = clock
        self._tz = timezone
        self._base = base_url.rstrip("/")
        self._hosts = tuple(allowed_hosts)
        self._max_threads = max_threads
        self._apply_transitions = apply_transitions

    async def check(self, member_id: str) -> InboxCheckReport:
        """Run one inbox check; budget, pause, warning and sign-out end it with a status."""
        decision = await self._policy.charge(
            member_id, ModuleName.INBOX, [BudgetCharge(kind=BudgetKind.INBOX_CHECKS_PER_DAY)]
        )
        if not decision.allowed:
            return InboxCheckReport(status=InboxStatus.REFUSED, detail=decision.detail)
        linkedin = BudgetedLinkedIn(
            self._pages,
            policy=self._policy,
            member_id=member_id,
            module=ModuleName.INBOX,
            pacing=self._pacing,
            allowed_hosts=self._hosts,
        )
        report = InboxCheckReport(status=InboxStatus.OK)
        try:
            listing = await linkedin.fetch(f"{self._base}/messaging/")
            conversations = parse_conversation_list(listing.html, base_url=f"{self._base}/")
            report.conversations = len(conversations)
            for conversation in conversations:
                if conversation.sponsored:
                    continue
                row_digest = _digest(conversation.snippet, conversation.time_text)
                state = await self._store.thread_state(member_id, conversation.thread_id)
                if state is not None and state.digest == row_digest:
                    report.unchanged += 1
                    continue
                if report.threads_opened >= self._max_threads:
                    break
                snapshot = await linkedin.fetch(conversation.url)
                report.threads_opened += 1
                thread = parse_thread(
                    snapshot.html,
                    url=conversation.url,
                    member_name=self._member_name,
                    now=self._clock(),
                    tz=self._tz,
                )
                event = await self._handle_thread(member_id, conversation, thread, report)
                await self._store.save_thread_state(
                    ThreadState(
                        member_id=member_id,
                        thread_id=conversation.thread_id,
                        digest=row_digest,
                        last_event_id=event.external_id
                        if event
                        else (state.last_event_id if state else None),
                        checked_at=self._clock(),
                    )
                )
        except ActionRefused as exc:
            report.status = InboxStatus.BUDGET_EXHAUSTED
            report.detail = exc.message
        except AccountHealthWarning as exc:
            report.status = InboxStatus.BLOCKED
            report.detail = exc.message
        except LinkedInSignedOut as exc:
            report.status = InboxStatus.SIGNED_OUT
            report.detail = exc.message
        report.actions_used = linkedin.actions_used
        return report

    async def _handle_thread(
        self,
        member_id: str,
        conversation: ConversationSummary,
        thread: LinkedInThread,
        report: InboxCheckReport,
    ) -> InboxEvent | None:
        incoming = thread.incoming_since_member()
        if not incoming:
            return None  # the member wrote last: nothing new to track
        text = "\n".join(m.text for m in incoming)
        headline = thread.headline
        label, confidence = classify_dm(text, headline=headline, inmail=conversation.inmail)
        if label not in JOB_CLASSES:
            return None  # personal chats are not stored
        latest = incoming[-1]
        opp = await self._link(member_id, headline, text)
        items = extract_action_items(
            text, label, now=self._clock(), tz=self._tz, opportunity_id=opp.id if opp else None
        )
        suggested = _SUGGESTED.get(label)
        event = InboxEvent(
            member_id=member_id,
            channel=InboxChannel.LINKEDIN_DM,
            external_id=f"linkedin:{thread.thread_id}:{_digest(latest.sender, latest.time_text, latest.text)[:16]}",
            thread_id=thread.thread_id,
            sender=thread.participant or conversation.participant or latest.sender,
            subject=headline[:300] or "LinkedIn message",
            snippet=text[:300],
            received_at=latest.sent_at or self._clock(),
            classification=label,
            confidence=confidence,
            opportunity_id=opp.id if opp else None,
            suggested_state=suggested,
            action_items=items,
        )
        if not await self._store.save_event(event):
            return None
        report.events.append(event)
        if opp is not None and suggested is not None:
            await self._move(member_id, opp, suggested, label)
        report.notified += await self._notify(member_id, event, label)
        return event

    async def _link(self, member_id: str, headline: str, text: str) -> Opportunity | None:
        """Match by the sender's company (headline), else a company named in the text."""
        if self._opportunities is None:
            return None
        company = company_from_headline(headline)
        candidates = await self._opportunities.list_for_member(member_id, limit=500)
        if company:
            matched = [o for o in candidates if companies_match(o.posting.company, company)]
            if matched:
                return matched[0]
        lowered = text.lower()
        named = [o for o in candidates if o.posting.company.lower() in lowered]
        return named[0] if len(named) == 1 else None

    async def _move(
        self, member_id: str, opp: Opportunity, target: LifecycleState, label: MessageClass
    ) -> None:
        store = self._opportunities
        if store is None or not self._apply_transitions or not can_transition(opp.state, target):
            return
        try:
            await store.transition(
                member_id, opp.id, target, reason=f"LinkedIn message: {label.value}", actor="inbox"
            )
        except InvalidTransition:
            return

    async def _notify(self, member_id: str, event: InboxEvent, label: MessageClass) -> int:
        kind = _NOTIFY.get(label)
        if kind is None:
            return 0
        notification = Notification(
            member_id=member_id,
            kind=kind,
            priority=Priority.HIGH,
            title=f"LinkedIn: {label.value.replace('_', ' ')} from {event.sender}"[:200],
            body=event.snippet[:1000],
            link=f"{self._base}/messaging/thread/{event.thread_id}/" if event.thread_id else None,
            opportunity_id=event.opportunity_id,
            dedupe_key=event.external_id,
        )
        for notifier in self._notifiers:
            await notifier.notify(notification)
        return len(self._notifiers)

    async def ingest_notification(self, member_id: str, message: MailMessage) -> InboxEvent | None:
        """Record a LinkedIn "new message" email as an extra signal (E4).

        Returns the stored event (or None if it is not a LinkedIn message notification
        or was already stored). No alert is sent: the DM itself is alerted when the
        inbox check reads it, so the member is not notified twice.
        """
        signal = parse_notification_email(message)
        if signal is None:
            return None
        event = InboxEvent(
            member_id=member_id,
            channel=InboxChannel.LINKEDIN_NOTIFICATION,
            external_id=signal.message_id,
            sender=signal.participant or message.from_address,
            subject=message.subject[:300],
            snippet=signal.snippet,
            received_at=signal.received_at,
            classification=MessageClass.RECRUITER_MESSAGE if signal.inmail else MessageClass.OTHER,
            confidence=0.6,
        )
        return event if await self._store.save_event(event) else None
