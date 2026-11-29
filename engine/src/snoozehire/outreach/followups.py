"""The single follow-up after N days with no reply (O5, BF23).

The spine's ``follow_ups`` schedule (H1) calls :meth:`FollowUpRunner.run` once a day.
A first email is due for its follow-up when it was sent, got no reply (an auto-reply
does not count), did not bounce, and ``follow_up_days`` have passed; the sender
re-checks all of that, plus suppression, caps and the kill switch, before sending.
The follow-up text is a fixed template with no new claims (QA1).
"""

from __future__ import annotations

from dataclasses import dataclass

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.jobs import OpportunityStore
from snoozehire.contracts.tools import SendEmailOutput, SendStatus

from .drafting import compose_follow_up
from .models import MessageStatus, OutreachMessage
from .pipeline import MemberProfiles
from .sender import Clock, OutreachSender, SendRequest
from .store import OutreachStore

__all__ = ["FollowUpResult", "FollowUpRunner"]


@dataclass(frozen=True, slots=True)
class FollowUpResult:
    """What happened to one due follow-up."""

    first_message_id: str
    contact_id: str
    output: SendEmailOutput


class FollowUpRunner:
    """Finds due follow-ups and sends them through the gated sender."""

    def __init__(
        self,
        *,
        store: OutreachStore,
        sender: OutreachSender,
        opportunities: OpportunityStore,
        profiles: MemberProfiles,
        clock: Clock = utc_now,
    ) -> None:
        self._store = store
        self._sender = sender
        self._opportunities = opportunities
        self._profiles = profiles
        self._clock = clock

    async def due(self, member_id: str) -> list[OutreachMessage]:
        """First emails of this campaign whose one follow-up is due now (O5)."""
        if not self._sender.settings.send_follow_up:
            return []
        now = self._clock()
        firsts = await self._store.list_messages(
            member_id, statuses=[MessageStatus.SENT], campaign=self._sender.settings.campaign
        )
        due: list[OutreachMessage] = []
        for message in firsts:
            if not message.follow_up_due(now):
                continue
            follow_key = self._sender.key_for(member_id, message.contact_id, 1)
            follow = await self._store.get_message(member_id, follow_key.value)
            if follow is not None and follow.status not in {
                MessageStatus.DRAFT,
                MessageStatus.DRY_RUN,
            }:
                continue
            if await self._store.suppression_for(member_id, message.to) is not None:
                continue
            due.append(message)
        return due

    async def run(self, member_id: str, *, limit: int = 25) -> list[FollowUpResult]:
        """Send every due follow-up (at most ``limit``); stops early once refused for a
        cap, a pause or the kill switch, since later ones would be refused too."""
        me = await self._profiles.contact_info(member_id)
        if me is None:
            return []
        results: list[FollowUpResult] = []
        for first in (await self.due(member_id))[:limit]:
            if first.opportunity_id is None:
                continue
            opp = await self._opportunities.get(member_id, first.opportunity_id)
            contact = await self._store.get_contact(member_id, first.contact_id)
            if opp is None or contact is None:
                continue
            composed = compose_follow_up(
                original_subject=first.subject,
                sender=me,
                posting=opp.posting,
                recipient_first_name=contact.first_name,
            )
            output = await self._sender.send(
                SendRequest(
                    member_id=member_id,
                    opportunity_id=opp.id,
                    contact_id=contact.id,
                    subject=composed.subject,
                    body=composed.body,
                    follow_up=True,
                    reason="scheduled follow-up (O5)",
                )
            )
            results.append(FollowUpResult(first.message_id, contact.id, output))
            if output.status is SendStatus.REFUSED and _stops_batch(output.detail):
                break
        return results


def _stops_batch(detail: str) -> bool:
    return detail.startswith(
        ("kill_switch", "paused", "cap_reached", "autonomy_off", "send_lock_busy")
    )
