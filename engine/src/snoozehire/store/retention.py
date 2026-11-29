"""The retention limit for other people's personal data (PV3, TM2, ADR-0009).

Recruiter contacts, outreach messages, inbox events (emails and LinkedIn messages),
their action items, logged LinkedIn posts (authors, text, addresses) and notification
records (they can name a recruiter) are deleted once they are older than the member's
``privacy.third_party_retention_days``. One member is pruned at a time, inside the
member's write lock.

What is **kept** on purpose:

* ``suppressions``: an opt-out must hold for good (O6), so the address stays;
* ``idempotency_keys``: hashed keys with no personal data that keep "never email the
  same person twice" true after the message rows are gone (R1). Contact IDs are
  derived from the address, so a contact found again later maps to the same key;
* a contact that still has a recent message.

Old ``send_email`` authorisations keep their grant but lose the recipient address.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func, or_, select

from snoozehire.contracts.policy import AuditEvent, AuditSink, SideEffectKind

from .db import Database, lock_member, rowcount
from .models import (
    ActionItemRow,
    AuthorizationRow,
    CollectorPostRow,
    ContactRow,
    InboxEventRow,
    NotificationRow,
    OutreachMessageRow,
)

__all__ = ["PruneReport", "prune_third_party_data"]


@dataclass(frozen=True, slots=True)
class PruneReport:
    """How many rows one retention pass removed or scrubbed (PV3)."""

    member_id: str
    cutoff: datetime
    inbox_events: int = 0
    action_items: int = 0
    outreach_messages: int = 0
    contacts: int = 0
    scrubbed_authorizations: int = 0
    collector_posts: int = 0
    notifications: int = 0

    @property
    def total(self) -> int:
        """Every row removed or scrubbed."""
        return (
            self.inbox_events
            + self.action_items
            + self.outreach_messages
            + self.contacts
            + self.scrubbed_authorizations
            + self.collector_posts
            + self.notifications
        )


async def prune_third_party_data(
    db: Database,
    member_id: str,
    *,
    retention_days: int,
    now: datetime,
    audit: AuditSink | None = None,
) -> PruneReport:
    """Delete ``member_id``'s third-party personal data older than ``retention_days``
    (PV3). Only counts are audited, never the data itself."""
    if retention_days < 1:
        msg = "retention_days must be >= 1"
        raise ValueError(msg)
    cutoff = now - timedelta(days=retention_days)
    async with db.transaction() as session:
        await lock_member(session, member_id)
        old_events = select(InboxEventRow.id).where(
            InboxEventRow.member_id == member_id, InboxEventRow.received_at < cutoff
        )
        # Action items go explicitly: the FK cascade is not relied on (SQLite pragma).
        items = await session.execute(
            delete(ActionItemRow)
            .where(ActionItemRow.member_id == member_id)
            .where(
                or_(ActionItemRow.inbox_event_id.in_(old_events), ActionItemRow.created_at < cutoff)
            )
            .execution_options(synchronize_session=False)
        )
        events = await session.execute(
            delete(InboxEventRow)
            .where(InboxEventRow.member_id == member_id, InboxEventRow.received_at < cutoff)
            .execution_options(synchronize_session=False)
        )
        last_activity = func.coalesce(
            OutreachMessageRow.replied_at,
            OutreachMessageRow.bounced_at,
            OutreachMessageRow.sent_at,
            OutreachMessageRow.created_at,
        )
        messages = await session.execute(
            delete(OutreachMessageRow)
            .where(OutreachMessageRow.member_id == member_id, last_activity < cutoff)
            .execution_options(synchronize_session=False)
        )
        still_mailed = select(OutreachMessageRow.contact_id).where(
            OutreachMessageRow.member_id == member_id, OutreachMessageRow.contact_id.is_not(None)
        )
        contacts = await session.execute(
            delete(ContactRow)
            .where(
                ContactRow.member_id == member_id,
                ContactRow.updated_at < cutoff,
                ContactRow.id.not_in(still_mailed),
            )
            .execution_options(synchronize_session=False)
        )
        grants = (
            (
                await session.execute(
                    select(AuthorizationRow).where(
                        AuthorizationRow.member_id == member_id,
                        AuthorizationRow.kind == SideEffectKind.SEND_EMAIL.value,
                        AuthorizationRow.granted_at < cutoff,
                    )
                )
            )
            .scalars()
            .all()
        )
        posts = await session.execute(
            delete(CollectorPostRow)
            .where(CollectorPostRow.member_id == member_id, CollectorPostRow.last_seen_at < cutoff)
            .execution_options(synchronize_session=False)
        )
        notifications = await session.execute(
            delete(NotificationRow)
            .where(NotificationRow.member_id == member_id, NotificationRow.at < cutoff)
            .execution_options(synchronize_session=False)
        )
        scrubbed = 0
        for grant in grants:
            if grant.request.get("recipient"):
                grant.request = {**grant.request, "recipient": None}
                scrubbed += 1
    report = PruneReport(
        member_id=member_id,
        cutoff=cutoff,
        inbox_events=rowcount(events),
        action_items=rowcount(items),
        outreach_messages=rowcount(messages),
        contacts=rowcount(contacts),
        scrubbed_authorizations=scrubbed,
        collector_posts=rowcount(posts),
        notifications=rowcount(notifications),
    )
    if audit is not None and report.total:
        counts = {k: v for k, v in asdict(report).items() if isinstance(v, int)}
        await audit.record(
            AuditEvent(
                member_id=member_id,
                actor="engine",
                action="retention.prune",
                target="third_party_data",
                outcome="pruned",
                reason=f"older than {retention_days} day(s) (PV3)",
                details={"cutoff": cutoff.isoformat(), **counts},
                at=now,
            )
        )
    return report
