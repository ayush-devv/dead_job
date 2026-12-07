"""OutreachSender: every send goes through the allowlist, suppression, the sent log and
the policy layer, exactly once (O4, O5, O7, S3, S6, R1, H4, H6, H7, M4)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from email.message import EmailMessage
from pathlib import Path

import pytest
from filelock import FileLock
from pydantic import SecretStr

from snoozehire.contracts.config import AutonomyConfig, SnoozeHireConfig
from snoozehire.contracts.connectors import (
    MailConnector,
    OutgoingEmail,
    SecretRef,
    SendResult,
    deterministic_message_id,
)
from snoozehire.contracts.errors import ConfigError
from snoozehire.contracts.jobs import LifecycleState, ParkInfo, ParkReason, ScreeningDecision
from snoozehire.contracts.policy import (
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    PauseReason,
    SideEffectOutcome,
)
from snoozehire.contracts.tools import SendStatus
from snoozehire.mail.connector import UNCERTAIN_PREFIX, ImapSmtpConnector
from snoozehire.mail.gates import PolicyOtpGate
from snoozehire.mail.sent_log import InMemorySentLog
from snoozehire.mail.settings import MailServerSettings
from snoozehire.mail.smtp import SmtpOutcome, SmtpResult
from snoozehire.outreach.models import (
    Contact,
    MessageClass,
    MessageStatus,
    OutreachMessage,
    Suppression,
    SuppressionReason,
    VerificationStatus,
    contact_id_for,
)
from snoozehire.outreach.sender import OutreachSender, SendRequest
from snoozehire.outreach.settings import OutreachSettings
from snoozehire.outreach.store import InMemoryOutreachStore, OutreachStore
from tests.contracts.fakes import InMemoryAuditSink, InMemoryOpportunityStore, InMemoryPolicy
from tests.mail.fakes import ASHA_EMAIL, MemorySecretStore
from tests.outreach.conftest import (
    MEMBER,
    SenderFactory,
    Setup,
    eligible_opportunity,
    email_posting,
    verified_contact,
)
from tests.outreach.helpers import FakeClock, FakeMailConnector, RecordingSleeper


def request_for(
    opportunity_id: str, contact: Contact, *, follow_up: bool = False, subject: str = "Backend role"
) -> SendRequest:
    return SendRequest(
        member_id=MEMBER,
        opportunity_id=opportunity_id,
        contact_id=contact.id,
        subject=subject,
        body="Hello, I built a FastAPI service handling 2,000 requests per second.",
        follow_up=follow_up,
    )


def test_fake_mail_satisfies_the_contract(mail: FakeMailConnector) -> None:
    assert isinstance(mail, MailConnector)
    assert isinstance(InMemoryOutreachStore(), OutreachStore)


# --------------------------------------------------------------------------- happy path


async def test_first_email_is_sent_logged_and_charged(
    make_sender: SenderFactory,
    setup_contact: Setup,
    mail: FakeMailConnector,
    policy: InMemoryPolicy,
    outreach_store: OutreachStore,
    opportunities: InMemoryOpportunityStore,
    audit: InMemoryAuditSink,
    clock: FakeClock,
) -> None:
    opp, contact = await setup_contact()
    sender = make_sender()

    out = await sender.send(request_for(opp.id, contact))

    assert out.status is SendStatus.SENT
    key = IdempotencyKey.for_email(MEMBER, contact.id, "default", 0)
    assert out.message_id == deterministic_message_id(key, "example.com")
    assert [m.to for m in mail.delivered] == [contact.email]
    assert mail.delivered[0].idempotency_key == key
    stored = await outreach_store.get_message(MEMBER, key.value)
    assert stored is not None
    assert stored.status is MessageStatus.SENT
    assert stored.sent_at == clock.now
    assert stored.follow_up_due_at == clock.now + timedelta(days=5)
    # The policy layer saw the send: key consumed, both caps charged.
    assert policy.keys[key.value] is SideEffectOutcome.DONE
    assert policy.used[(MEMBER, BudgetKind.EMAILS_PER_DAY, None)] == 1
    assert policy.used[(MEMBER, BudgetKind.CONTACTS_PER_COMPANY, "acme robotics")] == 1
    # The "email me" application now counts as submitted (E2).
    after = await opportunities.get(MEMBER, opp.id)
    assert after is not None
    assert after.state is LifecycleState.SUBMITTED
    assert [e.outcome for e in audit.events] == ["sent"]
    assert audit.events[0].details["message_id"] == out.message_id


async def test_message_id_is_the_same_for_every_sender_instance(
    make_sender: SenderFactory, setup_contact: Setup
) -> None:
    _, contact = await setup_contact()
    a, b = make_sender(), make_sender()
    key = a.key_for(MEMBER, contact.id, 0)
    assert a.message_id_for(key) == b.message_id_for(key)
    assert key == b.key_for(MEMBER, contact.id, 0)


# --------------------------------------------------------------------------- exactly once (R1)


async def test_second_send_is_a_duplicate_without_touching_smtp(
    make_sender: SenderFactory, setup_contact: Setup, mail: FakeMailConnector
) -> None:
    opp, contact = await setup_contact()
    sender = make_sender()
    assert (await sender.send(request_for(opp.id, contact))).status is SendStatus.SENT

    again = await sender.send(request_for(opp.id, contact, subject="A different subject"))

    assert again.status is SendStatus.DUPLICATE
    assert len(mail.attempts) == 1


async def test_reserved_key_blocks_a_resend_after_a_crash(
    make_sender: SenderFactory,
    setup_contact: Setup,
    mail: FakeMailConnector,
    policy: InMemoryPolicy,
) -> None:
    """A crash after authorize but before the sent log was written leaves the key
    reserved in the policy store; the next run must not send again (H3, R1)."""
    opp, contact = await setup_contact()
    key = IdempotencyKey.for_email(MEMBER, contact.id, "default", 0)
    policy.keys[key.value] = None  # reserved by the crashed run

    out = await make_sender().send(request_for(opp.id, contact))

    assert out.status is SendStatus.DUPLICATE
    assert mail.attempts == []


async def test_concurrent_sends_to_one_contact_send_once(
    make_sender: SenderFactory, setup_contact: Setup, mail: FakeMailConnector
) -> None:
    opp, contact = await setup_contact()
    sender = make_sender()

    results = await asyncio.gather(*(sender.send(request_for(opp.id, contact)) for _ in range(5)))

    statuses = sorted(r.status.value for r in results)
    assert statuses == ["duplicate"] * 4 + ["sent"]
    assert len(mail.delivered) == 1


class _GatedMail(FakeMailConnector):
    """Holds each send until ``gate`` opens, so a second send starts mid-delivery."""

    def __init__(self, clock: FakeClock) -> None:
        super().__init__(clock=clock)
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def send(self, message: OutgoingEmail) -> SendResult:
        self.attempts.append(message)
        self.started.set()
        await self.gate.wait()
        return self.deliver(message)


async def test_a_send_started_while_another_is_delivering_is_a_duplicate(
    make_sender: SenderFactory, setup_contact: Setup, clock: FakeClock
) -> None:
    """Seen under load: the second send read the first's ``sending`` row before the lock
    and was refused as "may have gone out" instead of waiting for it (R1 holds either
    way; the verdict was wrong)."""
    opp, contact = await setup_contact()
    mail = _GatedMail(clock)
    sender = make_sender(mail=mail)

    first = asyncio.create_task(sender.send(request_for(opp.id, contact)))
    await mail.started.wait()  # the first send has saved its row as sending
    second = asyncio.create_task(sender.send(request_for(opp.id, contact)))
    for _ in range(50):  # let the second reach the send lock
        await asyncio.sleep(0)
    mail.gate.set()

    assert (await first).status is SendStatus.SENT
    assert (await second).status is SendStatus.DUPLICATE
    assert len(mail.delivered) == 1


async def test_a_send_that_read_the_log_before_another_went_out_is_a_duplicate(
    make_sender: SenderFactory,
    setup_contact: Setup,
    outreach_store: OutreachStore,
    mail: FakeMailConnector,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Seen under load: a send read an empty sent log, then a concurrent one went out and
    moved the opportunity on, so the first's state check refused it ("cannot email in
    state ...") though the email it was asked to send had gone out: a duplicate."""
    opp, contact = await setup_contact()
    sender = make_sender()
    assert (await sender.send(request_for(opp.id, contact))).status is SendStatus.SENT

    real = outreach_store.get_message
    stale = [True]

    async def get_message(member_id: str, key: str) -> OutreachMessage | None:
        if stale:
            stale.pop()
            return None  # read before the other send went out
        return await real(member_id, key)

    monkeypatch.setattr(outreach_store, "get_message", get_message)
    out = await sender.send(request_for(opp.id, contact))

    assert out.status is SendStatus.DUPLICATE, out
    assert len(mail.delivered) == 1


async def test_same_person_in_two_posts_gets_one_first_email(
    make_sender: SenderFactory,
    opportunities: InMemoryOpportunityStore,
    outreach_store: OutreachStore,
    mail: FakeMailConnector,
) -> None:
    """O7: never email the same person twice per campaign, even from two posts."""
    first = await eligible_opportunity(opportunities, email_posting(post_id="7300000000000000001"))
    second = await eligible_opportunity(
        opportunities,
        email_posting(post_id="7300000000000000002").model_copy(
            update={"title": "Platform Engineer"}
        ),
    )
    assert first.id != second.id
    await outreach_store.upsert_contact(verified_contact(first.id))
    contact = await outreach_store.upsert_contact(verified_contact(second.id))
    assert contact.opportunity_ids == [first.id, second.id]
    sender = make_sender()

    assert (await sender.send(request_for(first.id, contact))).status is SendStatus.SENT
    out = await sender.send(request_for(second.id, contact))

    assert out.status is SendStatus.DUPLICATE
    assert len(mail.delivered) == 1


# --------------------------------------------------------------------------- allowlist (S3, M4)


async def test_unknown_contact_is_refused(
    make_sender: SenderFactory, setup_contact: Setup, mail: FakeMailConnector
) -> None:
    opp, _ = await setup_contact()
    ghost = verified_contact(opp.id, email="someone.else@acmerobotics.example")
    out = await make_sender().send(request_for(opp.id, ghost))
    assert out.status is SendStatus.REFUSED
    assert out.detail.startswith("not_allowlisted")
    assert mail.attempts == []


async def test_contact_of_another_opportunity_is_refused(
    make_sender: SenderFactory,
    setup_contact: Setup,
    opportunities: InMemoryOpportunityStore,
    mail: FakeMailConnector,
) -> None:
    _, contact = await setup_contact()
    other = await eligible_opportunity(
        opportunities, email_posting("Globex Systems", post_id="7300000000000000009")
    )
    out = await make_sender().send(request_for(other.id, contact))
    assert out.status is SendStatus.REFUSED
    assert "allowlist" in out.detail
    assert mail.attempts == []


async def test_another_members_contact_is_refused(
    make_sender: SenderFactory,
    setup_contact: Setup,
    outreach_store: OutreachStore,
    mail: FakeMailConnector,
) -> None:
    """TM2: a contact stored for another member is invisible to this member."""
    opp, _ = await setup_contact()
    theirs = await outreach_store.upsert_contact(
        verified_contact(opp.id, email="lee@globex.example", member_id="bob")
    )
    out = await make_sender().send(request_for(opp.id, theirs))
    assert out.status is SendStatus.REFUSED
    assert mail.attempts == []


@pytest.mark.parametrize(
    "status",
    [
        VerificationStatus.CATCH_ALL,
        VerificationStatus.RISKY,
        VerificationStatus.UNKNOWN,
        VerificationStatus.INVALID,
        VerificationStatus.UNCHECKED,
    ],
)
async def test_unverified_addresses_are_refused(
    make_sender: SenderFactory,
    opportunities: InMemoryOpportunityStore,
    outreach_store: OutreachStore,
    mail: FakeMailConnector,
    status: VerificationStatus,
) -> None:
    """O1, BF24: catch-all and every other non-verified status counts as unverified."""
    opp = await eligible_opportunity(opportunities)
    contact = await outreach_store.upsert_contact(verified_contact(opp.id, status=status))
    out = await make_sender().send(request_for(opp.id, contact))
    assert out.status is SendStatus.REFUSED
    assert status.value in out.detail
    assert mail.attempts == []


async def test_member_approval_allows_a_catch_all_address(
    make_sender: SenderFactory,
    opportunities: InMemoryOpportunityStore,
    outreach_store: OutreachStore,
) -> None:
    opp = await eligible_opportunity(opportunities)
    contact = verified_contact(opp.id, status=VerificationStatus.CATCH_ALL)
    contact = await outreach_store.upsert_contact(
        contact.model_copy(update={"member_approved": True})
    )
    assert (await make_sender().send(request_for(opp.id, contact))).status is SendStatus.SENT


async def test_failed_genuineness_is_refused(
    make_sender: SenderFactory,
    opportunities: InMemoryOpportunityStore,
    outreach_store: OutreachStore,
) -> None:
    opp = await eligible_opportunity(opportunities)
    contact = await outreach_store.upsert_contact(verified_contact(opp.id, genuine=False))
    out = await make_sender().send(request_for(opp.id, contact))
    assert out.status is SendStatus.REFUSED
    assert "genuineness" in out.detail


async def test_genuineness_can_be_switched_off(
    make_sender: SenderFactory,
    opportunities: InMemoryOpportunityStore,
    outreach_store: OutreachStore,
) -> None:
    opp = await eligible_opportunity(opportunities)
    contact = await outreach_store.upsert_contact(verified_contact(opp.id, genuine=False))
    settings = OutreachSettings(
        campaign="default", sender_domain="example.com", require_genuineness=False
    )
    out = await make_sender(settings=settings).send(request_for(opp.id, contact))
    assert out.status is SendStatus.SENT


@pytest.mark.parametrize("address", ["priya.raman@acmerobotics.example", "@acmerobotics.example"])
async def test_suppressed_address_or_domain_is_refused(
    make_sender: SenderFactory,
    setup_contact: Setup,
    outreach_store: OutreachStore,
    mail: FakeMailConnector,
    address: str,
) -> None:
    opp, contact = await setup_contact()
    await outreach_store.suppress(
        Suppression(member_id=MEMBER, address=address, reason=SuppressionReason.OPT_OUT)
    )
    out = await make_sender().send(request_for(opp.id, contact))
    assert out.status is SendStatus.REFUSED
    assert out.detail.startswith("suppressed")
    assert mail.attempts == []


async def test_skipped_or_parked_opportunity_is_refused(
    make_sender: SenderFactory, setup_contact: Setup, opportunities: InMemoryOpportunityStore
) -> None:
    opp, contact = await setup_contact()
    await opportunities.park(MEMBER, opp.id, ParkInfo(reason=ParkReason.LOW_CONFIDENCE))
    out = await make_sender().send(request_for(opp.id, contact))
    assert out.status is SendStatus.REFUSED
    assert out.detail.startswith("parked")

    await opportunities.unpark(MEMBER, opp.id, resolution="checked")
    await opportunities.record_screening(
        MEMBER,
        opp.id,
        ScreeningDecision(eligible=False, outcome=LifecycleState.SCREENED_SKIPPED),
    )
    out = await make_sender().send(request_for(opp.id, contact))
    assert out.status is SendStatus.REFUSED
    assert out.detail.startswith("wrong_state")


async def test_disabled_outreach_sends_nothing(
    make_sender: SenderFactory, setup_contact: Setup, mail: FakeMailConnector
) -> None:
    opp, contact = await setup_contact()
    settings = OutreachSettings(campaign="default", sender_domain="example.com", enabled=False)
    out = await make_sender(settings=settings).send(request_for(opp.id, contact))
    assert out.status is SendStatus.REFUSED
    assert mail.attempts == []


# --------------------------------------------------------------------------- policy (rule 3)


async def test_kill_switch_stops_sending(
    make_sender: SenderFactory,
    setup_contact: Setup,
    policy: InMemoryPolicy,
    mail: FakeMailConnector,
) -> None:
    opp, contact = await setup_contact()
    await policy.kill_switch.engage(member_id=None, reason="test", actor="admin:root")
    out = await make_sender().send(request_for(opp.id, contact))
    assert out.status is SendStatus.REFUSED
    assert out.detail.startswith("kill_switch")
    assert mail.attempts == []


async def test_bounce_pause_stops_sending(
    make_sender: SenderFactory,
    setup_contact: Setup,
    policy: InMemoryPolicy,
    mail: FakeMailConnector,
) -> None:
    opp, contact = await setup_contact()
    await policy.pause(MEMBER, ModuleName.OUTREACH, PauseReason.BOUNCE_THRESHOLD)
    out = await make_sender().send(request_for(opp.id, contact))
    assert out.status is SendStatus.REFUSED
    assert out.detail.startswith("paused")
    assert mail.attempts == []


async def test_autonomy_switch_off_stops_sending(
    make_sender: SenderFactory,
    setup_contact: Setup,
    policy: InMemoryPolicy,
    mail: FakeMailConnector,
) -> None:
    opp, contact = await setup_contact()
    policy.autonomy = AutonomyConfig(outreach_send=False)
    out = await make_sender().send(request_for(opp.id, contact))
    assert out.status is SendStatus.REFUSED
    assert out.detail.startswith("autonomy_off")
    assert mail.attempts == []


async def test_daily_email_cap_is_enforced(
    make_sender: SenderFactory,
    opportunities: InMemoryOpportunityStore,
    outreach_store: OutreachStore,
    policy: InMemoryPolicy,
    mail: FakeMailConnector,
) -> None:
    policy.limits[BudgetKind.EMAILS_PER_DAY] = 1
    sender = make_sender()
    results: list[SendStatus] = []
    for i, company in enumerate(["Acme Robotics", "Globex Systems"]):
        opp = await eligible_opportunity(
            opportunities, email_posting(company, post_id=f"73000000000000000{i}5")
        )
        slug = company.split()[0].lower()
        contact = await outreach_store.upsert_contact(
            verified_contact(opp.id, email=f"lead@{slug}.example", company=company)
        )
        results.append((await sender.send(request_for(opp.id, contact))).status)
    assert results == [SendStatus.SENT, SendStatus.REFUSED]
    assert len(mail.delivered) == 1


async def test_contacts_per_company_cap_is_enforced(
    make_sender: SenderFactory,
    opportunities: InMemoryOpportunityStore,
    outreach_store: OutreachStore,
    policy: InMemoryPolicy,
    mail: FakeMailConnector,
) -> None:
    """O7: at most N (default 2) contacts per company."""
    policy.limits[BudgetKind.CONTACTS_PER_COMPANY] = 2
    opp = await eligible_opportunity(opportunities)
    # Without the opportunity store the sender skips the lifecycle checks, so three
    # people at one company can be tried for the same opportunity.
    sender = make_sender(with_opportunities=False)
    statuses: list[SendStatus] = []
    for name in ["ana", "ben", "cy"]:
        contact = await outreach_store.upsert_contact(
            verified_contact(opp.id, email=f"{name}@acmerobotics.example")
        )
        statuses.append((await sender.send(request_for(opp.id, contact))).status)
    assert statuses == [SendStatus.SENT, SendStatus.SENT, SendStatus.REFUSED]
    assert len(mail.delivered) == 2


async def test_dry_run_sends_nothing_and_keeps_a_draft(
    make_sender: SenderFactory,
    setup_contact: Setup,
    outreach_store: OutreachStore,
    mail: FakeMailConnector,
    policy: InMemoryPolicy,
) -> None:
    """H4: dry run does everything except the send; a later real run still sends."""
    opp, contact = await setup_contact()
    dry = OutreachSettings(campaign="default", sender_domain="example.com", dry_run=True)

    out = await make_sender(settings=dry).send(request_for(opp.id, contact))

    assert out.status is SendStatus.DRY_RUN
    assert mail.attempts == []
    key = IdempotencyKey.for_email(MEMBER, contact.id, "default", 0)
    stored = await outreach_store.get_message(MEMBER, key.value)
    assert stored is not None
    assert stored.status is MessageStatus.DRY_RUN
    assert key.value not in policy.keys

    real = await make_sender().send(request_for(opp.id, contact))
    assert real.status is SendStatus.SENT


# --------------------------------------------------------------------------- delivery failures


async def test_one_failure_is_retried_with_the_same_message_id(
    make_sender: SenderFactory, setup_contact: Setup, clock: FakeClock
) -> None:
    opp, contact = await setup_contact()
    mail = FakeMailConnector(script=[SendStatus.FAILED, SendStatus.SENT], clock=clock)

    out = await make_sender(mail=mail).send(request_for(opp.id, contact))

    assert out.status is SendStatus.SENT
    assert len(mail.attempts) == 2
    assert mail.attempts[0].message_id == mail.attempts[1].message_id
    assert len(mail.delivered) == 1


async def test_two_failures_release_the_key_and_need_review(
    make_sender: SenderFactory,
    setup_contact: Setup,
    clock: FakeClock,
    policy: InMemoryPolicy,
    outreach_store: OutreachStore,
) -> None:
    opp, contact = await setup_contact()
    mail = FakeMailConnector(script=[SendStatus.FAILED, SendStatus.FAILED], clock=clock)

    out = await make_sender(mail=mail).send(request_for(opp.id, contact))

    assert out.status is SendStatus.FAILED
    key = IdempotencyKey.for_email(MEMBER, contact.id, "default", 0)
    assert key.value not in policy.keys  # provably not sent: released and refunded
    assert policy.used[(MEMBER, BudgetKind.EMAILS_PER_DAY, None)] == 0
    assert policy.completed[-1][1] is SideEffectOutcome.NOT_PERFORMED
    stored = await outreach_store.get_message(MEMBER, key.value)
    assert stored is not None
    assert stored.status is MessageStatus.FAILED
    assert stored.attempts == 1

    later = await make_sender().send(request_for(opp.id, contact))
    assert later.status is SendStatus.REFUSED
    assert later.detail.startswith("failed")


async def test_connector_errors_are_uncertain_and_never_retried_blindly(
    make_sender: SenderFactory,
    setup_contact: Setup,
    clock: FakeClock,
    policy: InMemoryPolicy,
    outreach_store: OutreachStore,
) -> None:
    """ADR-0006: an exception is completed UNCERTAIN and never retried blindly."""
    opp, contact = await setup_contact()
    mail = FakeMailConnector(script=[ConnectionError, ConnectionError], clock=clock)

    out = await make_sender(mail=mail).send(request_for(opp.id, contact))

    assert out.status is SendStatus.FAILED
    assert "uncertain" in out.detail
    assert "scripted connector failure" not in out.detail  # no raw server text (SEC1)
    assert len(mail.attempts) == 1  # no second attempt after an exception
    key = IdempotencyKey.for_email(MEMBER, contact.id, "default", 0)
    assert policy.keys[key.value] is SideEffectOutcome.UNCERTAIN
    stored = await outreach_store.get_message(MEMBER, key.value)
    assert stored is not None
    assert stored.status is MessageStatus.UNCERTAIN

    again = await make_sender(mail=mail).send(request_for(opp.id, contact))
    assert again.status is SendStatus.REFUSED
    assert again.detail.startswith("uncertain")
    assert len(mail.attempts) == 1


async def test_lost_acknowledgement_is_uncertain_not_sent(
    make_sender: SenderFactory,
    setup_contact: Setup,
    clock: FakeClock,
    policy: InMemoryPolicy,
    outreach_store: OutreachStore,
    opportunities: InMemoryOpportunityStore,
) -> None:
    """The server accepted the mail but the connection dropped before the reply. Nobody
    knows it went out, so it is neither retried nor recorded as sent (R1)."""
    opp, contact = await setup_contact()
    holder: list[FakeMailConnector] = []

    def accepted_then_dropped(message: OutgoingEmail) -> SendResult:
        holder[0].deliver(message)
        raise ConnectionResetError("connection dropped after DATA")

    mail = FakeMailConnector(script=[accepted_then_dropped, SendStatus.SENT], clock=clock)
    holder.append(mail)

    out = await make_sender(mail=mail).send(request_for(opp.id, contact))

    assert out.status is SendStatus.FAILED
    assert out.detail.startswith("uncertain")
    assert len(mail.attempts) == 1
    assert len(mail.delivered) == 1
    key = IdempotencyKey.for_email(MEMBER, contact.id, "default", 0)
    assert policy.keys[key.value] is SideEffectOutcome.UNCERTAIN
    stored = await outreach_store.get_message(MEMBER, key.value)
    assert stored is not None
    assert stored.status is MessageStatus.UNCERTAIN
    assert stored.follow_up_due_at is None
    current = await opportunities.get(MEMBER, opp.id)
    assert current is not None
    assert current.state is LifecycleState.SCREENED_ELIGIBLE


async def test_uncertain_connector_result_is_never_retried_or_counted_as_sent(
    make_sender: SenderFactory,
    setup_contact: Setup,
    clock: FakeClock,
    policy: InMemoryPolicy,
    outreach_store: OutreachStore,
) -> None:
    opp, contact = await setup_contact()

    def uncertain(message: OutgoingEmail) -> SendResult:
        return SendResult(
            status=SendStatus.FAILED,
            message_id=message.message_id,
            detail=f"{UNCERTAIN_PREFIX} connection lost after DATA",
        )

    mail = FakeMailConnector(script=[uncertain, SendStatus.SENT], clock=clock)

    out = await make_sender(mail=mail).send(request_for(opp.id, contact))

    assert out.status is SendStatus.FAILED
    assert len(mail.attempts) == 1
    assert not mail.delivered
    key = IdempotencyKey.for_email(MEMBER, contact.id, "default", 0)
    assert policy.keys[key.value] is SideEffectOutcome.UNCERTAIN
    assert policy.used[(MEMBER, BudgetKind.EMAILS_PER_DAY, None)] == 1  # not refunded
    stored = await outreach_store.get_message(MEMBER, key.value)
    assert stored is not None
    assert stored.status is MessageStatus.UNCERTAIN


async def test_real_connector_uncertain_smtp_is_recorded_uncertain(
    setup_contact: Setup,
    clock: FakeClock,
    sleeper: RecordingSleeper,
    policy: InMemoryPolicy,
    outreach_store: OutreachStore,
    opportunities: InMemoryOpportunityStore,
) -> None:
    """The reported chain with the real ImapSmtpConnector: SMTP loses the answer after
    DATA, the old retry saw the pending sent-log entry as a duplicate and recorded SENT.
    Now: one SMTP attempt, the key stays uncertain, no follow-up, no lifecycle move."""
    opp, contact = await setup_contact()
    transport = _UncertainTransport()
    settings = MailServerSettings(address=ASHA_EMAIL)
    connector = ImapSmtpConnector(
        MEMBER,
        settings,
        MemorySecretStore(
            {SecretRef(member_id=MEMBER, name=settings.app_password_secret).uri: "app-password"}
        ),
        PolicyOtpGate(policy),
        sent_log=InMemorySentLog(),
        smtp=transport,
        clock=clock,
    )
    sender = OutreachSender(
        policy=policy,
        store=outreach_store,
        mail=connector,
        settings=OutreachSettings(campaign="default", sender_domain=settings.message_id_domain),
        opportunities=opportunities,
        clock=clock,
        sleeper=sleeper,
    )

    out = await sender.send(request_for(opp.id, contact))

    assert out.status is SendStatus.FAILED
    assert out.detail.startswith("uncertain")
    assert transport.calls == 1
    key = IdempotencyKey.for_email(MEMBER, contact.id, "default", 0)
    assert policy.keys[key.value] is SideEffectOutcome.UNCERTAIN
    stored = await outreach_store.get_message(MEMBER, key.value)
    assert stored is not None
    assert stored.status is MessageStatus.UNCERTAIN
    assert stored.sent_at is None
    assert stored.follow_up_due_at is None
    current = await opportunities.get(MEMBER, opp.id)
    assert current is not None
    assert current.state is not LifecycleState.SUBMITTED

    again = await sender.send(request_for(opp.id, contact))
    assert again.status is SendStatus.REFUSED
    assert transport.calls == 1


class _UncertainTransport:
    """An SMTP transport whose connection drops after DATA (the server may have it)."""

    def __init__(self) -> None:
        self.calls = 0

    def send(
        self, settings: MailServerSettings, password: SecretStr, message: EmailMessage
    ) -> SmtpResult:
        del settings, password, message
        self.calls += 1
        return SmtpResult(SmtpOutcome.UNCERTAIN, "connection lost after DATA")

    def check(self, settings: MailServerSettings, password: SecretStr) -> SmtpResult:
        del settings, password
        return SmtpResult(SmtpOutcome.SENT)


# --------------------------------------------------------------------------- spacing and lock (O4)


async def test_sends_are_spaced_45_to_90_seconds(
    make_sender: SenderFactory,
    opportunities: InMemoryOpportunityStore,
    outreach_store: OutreachStore,
    sleeper: RecordingSleeper,
) -> None:
    sender = make_sender()
    for i, company in enumerate(["Acme Robotics", "Globex Systems", "Initech Labs"]):
        opp = await eligible_opportunity(
            opportunities, email_posting(company, post_id=f"73000000000000001{i}")
        )
        slug = company.split()[0].lower()
        contact = await outreach_store.upsert_contact(
            verified_contact(opp.id, email=f"lead@{slug}.example", company=company)
        )
        assert (await sender.send(request_for(opp.id, contact))).status is SendStatus.SENT
    assert len(sleeper.waits) == 2
    assert all(45 <= w <= 90 for w in sleeper.waits)


async def test_a_running_send_lock_refuses_a_second_run(
    make_sender: SenderFactory, setup_contact: Setup, tmp_path: Path, mail: FakeMailConnector
) -> None:
    opp, contact = await setup_contact()
    settings = OutreachSettings(campaign="default", sender_domain="example.com", lock_dir=tmp_path)
    other_run = FileLock(tmp_path / f"outreach-send-{MEMBER}.lock")
    other_run.acquire()
    try:
        out = await make_sender(settings=settings).send(request_for(opp.id, contact))
    finally:
        other_run.release()
    assert out.status is SendStatus.REFUSED
    assert out.detail.startswith("send_lock_busy")
    assert mail.attempts == []

    ok = await make_sender(settings=settings).send(request_for(opp.id, contact))
    assert ok.status is SendStatus.SENT


# --------------------------------------------------------------------------- follow-ups (O5)


async def test_follow_up_waits_until_due_then_threads_on_the_first_email(
    make_sender: SenderFactory,
    setup_contact: Setup,
    clock: FakeClock,
    mail: FakeMailConnector,
    policy: InMemoryPolicy,
) -> None:
    opp, contact = await setup_contact()
    sender = make_sender()
    first = await sender.send(request_for(opp.id, contact))

    early = await sender.send(request_for(opp.id, contact, follow_up=True))
    assert early.status is SendStatus.REFUSED
    assert early.detail.startswith("not_due")

    clock.advance(days=5)
    follow = await sender.send(
        request_for(opp.id, contact, follow_up=True, subject="Re: Backend role")
    )

    assert follow.status is SendStatus.SENT
    assert mail.delivered[-1].in_reply_to == first.message_id
    assert mail.delivered[-1].idempotency_key == IdempotencyKey.for_email(
        MEMBER, contact.id, "default", 1
    )
    # The follow-up is a second email to the same person, not a second contact.
    assert policy.used[(MEMBER, BudgetKind.CONTACTS_PER_COMPANY, "acme robotics")] == 1
    assert policy.used[(MEMBER, BudgetKind.EMAILS_PER_DAY, None)] == 2

    once_more = await sender.send(request_for(opp.id, contact, follow_up=True))
    assert once_more.status is SendStatus.DUPLICATE


async def test_no_follow_up_after_a_reply_or_without_a_first_email(
    make_sender: SenderFactory,
    setup_contact: Setup,
    clock: FakeClock,
    outreach_store: OutreachStore,
) -> None:
    opp, contact = await setup_contact()
    sender = make_sender()
    missing = await sender.send(request_for(opp.id, contact, follow_up=True))
    assert missing.status is SendStatus.REFUSED

    await sender.send(request_for(opp.id, contact))
    key = IdempotencyKey.for_email(MEMBER, contact.id, "default", 0)
    first = await outreach_store.get_message(MEMBER, key.value)
    assert first is not None
    await outreach_store.save_message(
        first.model_copy(update={"reply_class": MessageClass.POSITIVE_REPLY})
    )
    clock.advance(days=6)
    out = await sender.send(request_for(opp.id, contact, follow_up=True))
    assert out.status is SendStatus.REFUSED
    assert out.detail.startswith("replied")


async def test_follow_ups_can_be_disabled(
    make_sender: SenderFactory, setup_contact: Setup, clock: FakeClock
) -> None:
    opp, contact = await setup_contact()
    settings = OutreachSettings(
        campaign="default", sender_domain="example.com", send_follow_up=False
    )
    sender = make_sender(settings=settings)
    await sender.send(request_for(opp.id, contact))
    clock.advance(days=10)
    out = await sender.send(request_for(opp.id, contact, follow_up=True))
    assert out.status is SendStatus.REFUSED


# --------------------------------------------------------------------------- settings


def test_settings_from_config_need_a_mail_address() -> None:
    with pytest.raises(ConfigError):
        OutreachSettings.from_config(SnoozeHireConfig())
    config = SnoozeHireConfig.model_validate(
        {
            "dry_run": True,
            "mail": {"enabled": True, "address": "asha.test@example.com"},
            "outreach": {"campaign": "winter"},
            "caps": {"follow_up_days": 7},
        }
    )
    settings = OutreachSettings.from_config(config)
    assert settings.sender_domain == "example.com"
    assert settings.campaign == "winter"
    assert settings.follow_up_days == 7
    assert settings.dry_run is True
    assert (settings.spacing_min_s, settings.spacing_max_s) == (45.0, 90.0)


def test_settings_validate_spacing_and_domain() -> None:
    with pytest.raises(ValueError, match="spacing"):
        OutreachSettings(
            campaign="c", sender_domain="example.com", spacing_min_s=10, spacing_max_s=5
        )
    with pytest.raises(ValueError, match="domain"):
        OutreachSettings(campaign="c", sender_domain="localhost")


def test_contact_ids_are_deterministic_per_member_and_address() -> None:
    assert contact_id_for("asha", "A@B.example") == contact_id_for("asha", "a@b.example")
    assert contact_id_for("asha", "a@b.example") != contact_id_for("bob", "a@b.example")


async def test_sender_without_an_opportunity_store_still_gates(
    make_sender: SenderFactory, setup_contact: Setup, mail: FakeMailConnector
) -> None:
    opp, contact = await setup_contact()
    sender: OutreachSender = make_sender(with_opportunities=False)
    assert (await sender.send(request_for(opp.id, contact))).status is SendStatus.SENT
    assert (await sender.send(request_for(opp.id, contact))).status is SendStatus.DUPLICATE
    assert len(mail.delivered) == 1
