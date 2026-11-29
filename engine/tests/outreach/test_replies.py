"""Reply classification, suppression, the bounce auto-pause and write-back (O5, O6, S6,
BF23)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from snoozehire.contracts.connectors import MailMessage, MessageClass, NotificationKind, Priority
from snoozehire.contracts.driver import FakeDriver, StepKind, StepResult
from snoozehire.contracts.jobs import LifecycleState
from snoozehire.contracts.policy import ModuleName, PauseReason
from snoozehire.contracts.resume import ContactInfo
from snoozehire.contracts.tools import SendStatus
from snoozehire.outreach.drafting import OPT_OUT_LINE
from snoozehire.outreach.followups import FollowUpRunner
from snoozehire.outreach.models import MessageStatus, OutreachMessage
from snoozehire.outreach.replies import (
    ReplyClassification,
    ReplyProcessor,
    bounce_rate,
    classify_reply_rules,
    strip_quoted,
)
from snoozehire.outreach.sender import SendRequest
from snoozehire.outreach.settings import OutreachSettings
from snoozehire.outreach.store import InMemoryOutreachStore
from tests.contracts.fakes import InMemoryOpportunityStore, InMemoryPolicy
from tests.outreach.conftest import (
    MEMBER,
    POSTER_EMAIL,
    SenderFactory,
    Setup,
    eligible_opportunity,
    email_posting,
    verified_contact,
)
from tests.outreach.helpers import FakeClock, FakeMailConnector, RecordingNotifier, StaticProfiles


def reply(
    text: str,
    *,
    subject: str = "Re: Backend role",
    sender: str = POSTER_EMAIL,
    in_reply_to: str | None = None,
    message_id: str = "<reply-1@acmerobotics.example>",
    headers: dict[str, str] | None = None,
    clock: FakeClock | None = None,
) -> MailMessage:
    all_headers = dict(headers or {})
    if in_reply_to:
        all_headers["In-Reply-To"] = in_reply_to
    return MailMessage(
        message_id=message_id,
        from_address=sender,
        subject=subject,
        received_at=(clock or FakeClock()).now + timedelta(hours=2),
        text=text,
        headers=all_headers,
    )


QUOTED_OURS = f"\n\nOn Mon, 30 Nov 2026 at 09:00, Asha Test <asha.test@example.com> wrote:\n> Hi Priya,\n> {OPT_OUT_LINE}\n"


@pytest.mark.parametrize(
    ("text", "subject", "headers", "expected"),
    [
        (
            "Thanks! Can we schedule a call on Thursday?",
            "Re: Backend role",
            {},
            MessageClass.POSITIVE_REPLY,
        ),
        (
            "I've forwarded your profile to the hiring manager.",
            "Re: Backend role",
            {},
            MessageClass.POSITIVE_REPLY,
        ),
        (
            "Please apply via our careers page so it reaches the team.",
            "Re: x",
            {},
            MessageClass.APPLY_VIA_CAREERS,
        ),
        ("Unfortunately the position has been filled.", "Re: x", {}, MessageClass.REJECTION),
        ("I am out of the office until Monday.", "Automatic reply: x", {}, MessageClass.AUTO_REPLY),
        ("Away.", "Re: x", {"Auto-Submitted": "auto-replied"}, MessageClass.AUTO_REPLY),
        ("Please unsubscribe me.", "Re: x", {}, MessageClass.OPT_OUT),
        ("Do not email me again.", "Re: x", {}, MessageClass.OPT_OUT),
        ("Address not found", "Delivery Status Notification (Failure)", {}, MessageClass.BOUNCE),
    ],
)
def test_reply_rules(
    text: str, subject: str, headers: dict[str, str], expected: MessageClass
) -> None:
    label, _ = classify_reply_rules(reply(text + QUOTED_OURS, subject=subject, headers=headers))
    assert label is expected


def test_quoted_opt_out_line_is_not_an_opt_out() -> None:
    """Every reply quotes our email, which offers "reply unsubscribe"; that is not one."""
    text = "Sounds good, let's connect next week." + QUOTED_OURS
    assert "unsubscribe" not in strip_quoted(text)
    label, opt_out = classify_reply_rules(reply(text))
    assert label is MessageClass.POSITIVE_REPLY
    assert not opt_out
    assert classify_reply_rules(reply("Noted, thanks." + QUOTED_OURS))[0] is None


def test_bounce_rate_needs_a_minimum_sample() -> None:
    def message(i: int, status: MessageStatus) -> OutreachMessage:
        return OutreachMessage(
            member_id=MEMBER,
            contact_id=f"c-{i:024x}",
            campaign="default",
            sequence=0,
            idempotency_key=f"k{i}",
            message_id=f"<m{i}@example.com>",
            to=f"p{i}@acme.example",
            subject="s",
            body_text="b",
            status=status,
            sent_at=FakeClock().now + timedelta(minutes=i),
        )

    one_of_one = [message(0, MessageStatus.BOUNCED)]
    assert bounce_rate(one_of_one, window=50, min_sample=20) == 0.05
    two = [message(0, MessageStatus.BOUNCED), message(1, MessageStatus.BOUNCED)]
    assert bounce_rate(two, window=50, min_sample=20) == 0.1


async def sent_first_email(make_sender: SenderFactory, setup_contact: Setup) -> tuple[str, str]:
    opp, contact = await setup_contact()
    out = await make_sender().send(
        SendRequest(
            member_id=MEMBER,
            opportunity_id=opp.id,
            contact_id=contact.id,
            subject="Backend role",
            body="Hello",
        )
    )
    assert out.status is SendStatus.SENT
    assert out.message_id is not None
    return opp.id, out.message_id


def processor(
    store: InMemoryOutreachStore,
    policy: InMemoryPolicy,
    opportunities: InMemoryOpportunityStore,
    clock: FakeClock,
    *,
    notifier: RecordingNotifier | None = None,
    driver: FakeDriver | None = None,
) -> ReplyProcessor:
    return ReplyProcessor(
        store=store,
        policy=policy,
        settings=OutreachSettings(campaign="default", sender_domain="example.com"),
        opportunities=opportunities,
        driver=driver,
        notifiers=[notifier] if notifier else [],
        clock=clock,
    )


async def test_positive_reply_is_written_back_and_notified(
    make_sender: SenderFactory,
    setup_contact: Setup,
    outreach_store: InMemoryOutreachStore,
    policy: InMemoryPolicy,
    opportunities: InMemoryOpportunityStore,
    clock: FakeClock,
) -> None:
    opp_id, first_id = await sent_first_email(make_sender, setup_contact)
    notifier = RecordingNotifier()
    proc = processor(outreach_store, policy, opportunities, clock, notifier=notifier)

    [outcome] = await proc.process(
        MEMBER,
        [reply("Happy to chat, are you available Thursday?" + QUOTED_OURS, in_reply_to=first_id)],
    )

    assert outcome.classification is MessageClass.POSITIVE_REPLY
    assert outcome.transitioned_to is LifecycleState.ACKNOWLEDGED
    assert outcome.event.external_id == "<reply-1@acmerobotics.example>"
    assert outcome.event.thread_id == first_id
    assert outcome.event.opportunity_id == opp_id
    opp = await opportunities.get(MEMBER, opp_id)
    assert opp is not None
    assert opp.state is LifecycleState.ACKNOWLEDGED
    first = await outreach_store.find_message_by_message_id(MEMBER, first_id)
    assert first is not None
    assert first.reply_class is MessageClass.POSITIVE_REPLY
    assert [n.kind for n in notifier.sent] == [NotificationKind.RECRUITER_DM]
    assert notifier.sent[0].priority is Priority.HIGH

    # The same reply fetched again is deduplicated by its Message-ID.
    again = await proc.process(MEMBER, [reply("Happy to chat", in_reply_to=first_id)])
    assert again == []


async def test_reply_cancels_the_follow_up(
    make_sender: SenderFactory,
    setup_contact: Setup,
    outreach_store: InMemoryOutreachStore,
    policy: InMemoryPolicy,
    opportunities: InMemoryOpportunityStore,
    clock: FakeClock,
    asha_contact: ContactInfo,
) -> None:
    _, first_id = await sent_first_email(make_sender, setup_contact)
    proc = processor(outreach_store, policy, opportunities, clock)
    # Matched by the sender address alone (no In-Reply-To header).
    await proc.process(MEMBER, [reply("Unfortunately we are not hiring for this role anymore.")])
    clock.advance(days=6)
    runner = FollowUpRunner(
        store=outreach_store,
        sender=make_sender(),
        opportunities=opportunities,
        profiles=StaticProfiles(MEMBER, asha_contact),
        clock=clock,
    )
    assert await runner.due(MEMBER) == []
    first = await outreach_store.find_message_by_message_id(MEMBER, first_id)
    assert first is not None
    assert first.reply_class is MessageClass.REJECTION


async def test_auto_reply_keeps_the_follow_up(
    make_sender: SenderFactory,
    setup_contact: Setup,
    outreach_store: InMemoryOutreachStore,
    policy: InMemoryPolicy,
    opportunities: InMemoryOpportunityStore,
    clock: FakeClock,
    asha_contact: ContactInfo,
) -> None:
    _, first_id = await sent_first_email(make_sender, setup_contact)
    proc = processor(outreach_store, policy, opportunities, clock)
    [outcome] = await proc.process(
        MEMBER,
        [
            reply(
                "I'm out of the office this week.", subject="Automatic reply", in_reply_to=first_id
            )
        ],
    )
    assert outcome.classification is MessageClass.AUTO_REPLY
    clock.advance(days=5, minutes=1)
    runner = FollowUpRunner(
        store=outreach_store,
        sender=make_sender(),
        opportunities=opportunities,
        profiles=StaticProfiles(MEMBER, asha_contact),
        clock=clock,
    )
    assert len(await runner.due(MEMBER)) == 1


async def test_opt_out_is_suppressed_permanently(
    make_sender: SenderFactory,
    setup_contact: Setup,
    outreach_store: InMemoryOutreachStore,
    policy: InMemoryPolicy,
    opportunities: InMemoryOpportunityStore,
    clock: FakeClock,
) -> None:
    opp_id, first_id = await sent_first_email(make_sender, setup_contact)
    proc = processor(outreach_store, policy, opportunities, clock)
    [outcome] = await proc.process(
        MEMBER, [reply("Please remove me from your list.", in_reply_to=first_id)]
    )
    assert outcome.classification is MessageClass.OPT_OUT
    assert outcome.suppressed
    assert await outreach_store.suppression_for(MEMBER, POSTER_EMAIL) is not None

    # A new campaign to the same person is refused: opt-outs are permanent (O6).
    later = make_sender(
        settings=OutreachSettings(campaign="spring", sender_domain="example.com"),
        with_opportunities=False,
    )
    contact = await outreach_store.find_contact_by_email(MEMBER, POSTER_EMAIL)
    assert contact is not None
    out = await later.send(
        SendRequest(
            member_id=MEMBER,
            opportunity_id=opp_id,
            contact_id=contact.id,
            subject="Hi",
            body="Hello",
        )
    )
    assert out.status is SendStatus.REFUSED
    assert out.detail.startswith("suppressed")


async def test_bounce_suppresses_and_pauses_above_the_threshold(
    make_sender: SenderFactory,
    outreach_store: InMemoryOutreachStore,
    policy: InMemoryPolicy,
    opportunities: InMemoryOpportunityStore,
    clock: FakeClock,
) -> None:
    sender = make_sender(with_opportunities=False)
    message_ids: list[str] = []
    for i in range(3):
        company = f"Company{i} Labs"
        opp = await eligible_opportunity(
            opportunities, email_posting(company, post_id=f"73000000000000003{i}")
        )
        contact = await outreach_store.upsert_contact(
            verified_contact(opp.id, email=f"lead{i}@company{i}.example", company=company)
        )
        out = await sender.send(
            SendRequest(
                member_id=MEMBER,
                opportunity_id=opp.id,
                contact_id=contact.id,
                subject="Hi",
                body="Hello",
            )
        )
        assert out.message_id is not None
        message_ids.append(out.message_id)
    proc = processor(outreach_store, policy, opportunities, clock)

    def bounce(i: int) -> MailMessage:
        return reply(
            f"Your message to lead{i}@company{i}.example couldn't be delivered.\n"
            f"Original-Message-ID: {message_ids[i]}",
            subject="Delivery Status Notification (Failure)",
            sender="mailer-daemon@googlemail.com",
            message_id=f"<bounce-{i}@googlemail.com>",
        )

    [first] = await proc.process(MEMBER, [bounce(0)])
    assert first.classification is MessageClass.BOUNCE
    assert first.suppressed
    assert not first.paused
    assert await policy.paused_reason(MEMBER, ModuleName.OUTREACH) is None
    bounced = await outreach_store.find_message_by_message_id(MEMBER, message_ids[0])
    assert bounced is not None
    assert bounced.status is MessageStatus.BOUNCED

    [second] = await proc.process(MEMBER, [bounce(1)])
    assert second.paused  # 2 / 20 = 10% > 5%
    assert await policy.paused_reason(MEMBER, ModuleName.OUTREACH) is PauseReason.BOUNCE_THRESHOLD

    # S6: with outreach paused, the next first email is refused by the policy layer.
    opp = await eligible_opportunity(
        opportunities, email_posting("Newco Labs", post_id="7300000000000000399")
    )
    contact = await outreach_store.upsert_contact(
        verified_contact(opp.id, email="lead@newco.example", company="Newco Labs")
    )
    out = await make_sender(with_opportunities=False).send(
        SendRequest(
            member_id=MEMBER,
            opportunity_id=opp.id,
            contact_id=contact.id,
            subject="Hi",
            body="Hello",
        )
    )
    assert out.status is SendStatus.REFUSED
    assert out.detail.startswith("paused")


async def test_unmatched_mail_is_ignored(
    outreach_store: InMemoryOutreachStore,
    policy: InMemoryPolicy,
    opportunities: InMemoryOpportunityStore,
    clock: FakeClock,
) -> None:
    proc = processor(outreach_store, policy, opportunities, clock)
    assert await proc.process(MEMBER, [reply("Newsletter", sender="news@unrelated.example")]) == []


async def test_inconclusive_reply_uses_the_tool_less_classifier(
    make_sender: SenderFactory,
    setup_contact: Setup,
    outreach_store: InMemoryOutreachStore,
    policy: InMemoryPolicy,
    opportunities: InMemoryOpportunityStore,
    clock: FakeClock,
) -> None:
    _, first_id = await sent_first_email(make_sender, setup_contact)
    driver = FakeDriver().queue(
        StepResult.ok(ReplyClassification(category=MessageClass.POSITIVE_REPLY, confidence=0.7)),
        kind=StepKind.CLASSIFY_REPLY,
    )
    proc = processor(outreach_store, policy, opportunities, clock, driver=driver)
    [outcome] = await proc.process(MEMBER, [reply("Noted, will get back.", in_reply_to=first_id)])
    assert outcome.classification is MessageClass.POSITIVE_REPLY
    [spec] = driver.calls
    assert spec.tools == []
    assert spec.untrusted_keys == ["email"]


async def test_mail_filter_and_poll_use_the_connector_read_only(
    make_sender: SenderFactory,
    setup_contact: Setup,
    outreach_store: InMemoryOutreachStore,
    policy: InMemoryPolicy,
    opportunities: InMemoryOpportunityStore,
    clock: FakeClock,
) -> None:
    _, first_id = await sent_first_email(make_sender, setup_contact)
    proc = processor(outreach_store, policy, opportunities, clock)
    mail = FakeMailConnector(
        inbox=[reply("Let's schedule a call.", in_reply_to=first_id)], clock=clock
    )
    outcomes = await proc.poll(MEMBER, mail)
    assert [o.classification for o in outcomes] == [MessageClass.POSITIVE_REPLY]
    [mail_filter] = mail.filters
    assert POSTER_EMAIL in mail_filter.sender_addresses
    assert "acmerobotics.example" in mail_filter.sender_domains
    assert mail.attempts == []  # nothing is ever sent while reading replies
