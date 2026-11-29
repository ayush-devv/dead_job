"""LinkedIn inbox monitor on fixtures (Stage 8 exit: fixture DMs show up as InboxEvents
with alerts), plus parsing, classification, action items and notification mail (E4, E5,
E6, S1, S7)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from snoozehire.collector.linkedin import FixturePageSource, Pacing
from snoozehire.contracts.connectors import (
    ActionItemKind,
    InboxChannel,
    MailMessage,
    MessageClass,
    NotificationKind,
)
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.policy import BudgetKind, ModuleName, PauseReason
from snoozehire.inbox.classify import classify_dm, extract_action_items, extract_deadline
from snoozehire.inbox.parser import (
    parse_conversation_list,
    parse_linkedin_time,
    parse_notification_email,
    parse_thread,
    thread_id_from_url,
)
from snoozehire.inbox.reader import InboxStatus, LinkedInInboxReader
from snoozehire.inbox.store import InboxStore, InMemoryInboxStore
from tests.contracts.fakes import InMemoryOpportunityStore, InMemoryPolicy
from tests.outreach.helpers import T0, FakeClock, RecordingNotifier, fixture_text

MEMBER = "asha"
RECRUITER = "https://www.linkedin.com/messaging/thread/2-R2xvYmV4LXJlY3J1aXRlcg==/"
ASSESSMENT = "https://www.linkedin.com/messaging/thread/2-SW5pdGVjaC1hc3Nlc3NtZW50/"
FRIEND = "https://www.linkedin.com/messaging/thread/2-QXNoYS1yZXBsaWVk/"
PAGES = {
    "/messaging/": fixture_text("messaging_list.html"),
    RECRUITER: fixture_text("messaging_thread_recruiter.html"),
    ASSESSMENT: fixture_text("messaging_thread_assessment.html"),
    FRIEND: fixture_text("messaging_thread_friend.html"),
}


# --------------------------------------------------------------------------- parsing


def test_conversation_list_parsing() -> None:
    rows = parse_conversation_list(fixture_text("messaging_list.html"))
    assert [r.participant for r in rows] == [
        "Lena Recruiter",
        "Omar Hiring",
        "Kai Friend",
        "Premium Careers",
    ]
    assert rows[0].thread_id == "2-R2xvYmV4LXJlY3J1aXRlcg=="
    assert rows[0].url == RECRUITER
    assert rows[0].inmail
    assert rows[0].unread
    assert rows[3].sponsored
    assert not rows[1].unread


def test_thread_parsing_marks_the_members_own_messages() -> None:
    thread = parse_thread(
        fixture_text("messaging_thread_assessment.html"),
        url=ASSESSMENT,
        member_name="Asha Test",
        now=T0,
        tz="Asia/Kolkata",
    )
    assert thread.participant == "Omar Hiring"
    assert thread.headline == "Engineering Manager at Initech Labs"
    assert [m.from_member for m in thread.messages] == [True, False]
    latest = thread.latest_incoming
    assert latest is not None
    assert "hackerrank" in latest.text
    assert latest.sent_at == datetime(2026, 11, 28, 3, 35, tzinfo=UTC)  # 9:05 IST
    friend = parse_thread(
        fixture_text("messaging_thread_friend.html"), url=FRIEND, member_name="Asha Test", now=T0
    )
    assert friend.latest_incoming is None
    assert friend.incoming_since_member() == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("10:42 AM", datetime(2026, 11, 30, 10, 42, tzinfo=UTC)),
        ("Yesterday", datetime(2026, 11, 29, 12, 0, tzinfo=UTC)),
        ("Fri", datetime(2026, 11, 27, 12, 0, tzinfo=UTC)),
        ("Nov 28", datetime(2026, 11, 28, 12, 0, tzinfo=UTC)),
        ("Dec 20", datetime(2025, 12, 20, 12, 0, tzinfo=UTC)),  # a past stamp, last year
    ],
)
def test_linkedin_times(text: str, expected: datetime) -> None:
    assert parse_linkedin_time(text, now=T0) == expected


def test_thread_id_from_url() -> None:
    assert thread_id_from_url(RECRUITER) == "2-R2xvYmV4LXJlY3J1aXRlcg=="
    assert thread_id_from_url("https://www.linkedin.com/feed/") is None


# --------------------------------------------------------------------------- classification


@pytest.mark.parametrize(
    ("text", "headline", "inmail", "expected"),
    [
        (
            "We are pleased to offer you the role. Offer letter attached.",
            "",
            False,
            MessageClass.OFFER,
        ),
        (
            "Please finish this test: https://www.hackerrank.com/test/x",
            "",
            False,
            MessageClass.ASSESSMENT,
        ),
        ("Here's the take-home assignment for the next round.", "", False, MessageClass.ASSESSMENT),
        (
            "Could we schedule a call? https://calendly.com/x/30min",
            "",
            False,
            MessageClass.INTERVIEW,
        ),
        ("Unfortunately we decided not moving forward.", "", False, MessageClass.REJECTION),
        (
            "Hi, we have a backend role open on my team.",
            "Recruiter at Globex Systems",
            False,
            MessageClass.RECRUITER_MESSAGE,
        ),
        ("Hello there, a quick question.", "", True, MessageClass.RECRUITER_MESSAGE),
        (
            "Are you coming to the meetup?",
            "Designer at Wayne Enterprises",
            False,
            MessageClass.OTHER,
        ),
    ],
)
def test_dm_classification(text: str, headline: str, inmail: bool, expected: MessageClass) -> None:
    assert classify_dm(text, headline=headline, inmail=inmail)[0] is expected


def test_action_items_and_deadlines() -> None:
    text = (
        "Please complete the coding assessment by December 4: https://www.hackerrank.com/test/abc."
    )
    deadline = extract_deadline(text, now=T0, tz="Asia/Kolkata")
    assert deadline == datetime(2026, 12, 4, 18, 29, tzinfo=UTC)  # 23:59 IST
    [item] = extract_action_items(
        text, MessageClass.ASSESSMENT, now=T0, tz="Asia/Kolkata", opportunity_id="opp-1"
    )
    assert item.kind is ActionItemKind.CODING_ASSESSMENT
    assert item.platform == "hackerrank"
    assert item.url == "https://www.hackerrank.com/test/abc"
    assert item.deadline == deadline
    assert item.opportunity_id == "opp-1"
    assert extract_deadline("due 2027-01-15", now=T0) == datetime(2027, 1, 15, 23, 59, tzinfo=UTC)
    assert extract_deadline("no date here", now=T0) is None
    [schedule] = extract_action_items(
        "Pick a slot https://calendly.com/x", MessageClass.INTERVIEW, now=T0
    )
    assert schedule.kind is ActionItemKind.SCHEDULE_INTERVIEW


# --------------------------------------------------------------------------- reader


def make_reader(
    *,
    policy: InMemoryPolicy | None = None,
    store: InMemoryInboxStore | None = None,
    opportunities: InMemoryOpportunityStore | None = None,
    notifier: RecordingNotifier | None = None,
    pages: dict[str, str] | None = None,
    max_threads: int = 10,
) -> tuple[LinkedInInboxReader, FixturePageSource, InMemoryPolicy, InMemoryInboxStore]:
    policy = policy or InMemoryPolicy()
    store = store or InMemoryInboxStore()
    source = FixturePageSource(pages if pages is not None else PAGES)
    reader = LinkedInInboxReader(
        pages=source,
        policy=policy,
        store=store,
        member_name="Asha Test",
        opportunities=opportunities,
        notifiers=[notifier] if notifier else [],
        pacing=Pacing(min_s=0, max_s=0),
        clock=FakeClock(),
        timezone="Asia/Kolkata",
        max_threads=max_threads,
    )
    return reader, source, policy, store


async def submitted(store: InMemoryOpportunityStore, company: str, post_id: str) -> str:
    result = await store.upsert_posting(
        MEMBER,
        JobPosting(
            title="Engineer",
            company=company,
            apply_route=ApplyRoute(
                kind=ApplyRouteKind.EXTERNAL_PORTAL, url="https://jobs.example/1"
            ),
            source_refs=[SourceRef(source=SourceKind.ATS_BOARD_API, source_job_id=post_id)],
        ),
    )
    opp_id = result.opportunity.id
    for state in (
        LifecycleState.SCREENED_ELIGIBLE,
        LifecycleState.PREPARED,
        LifecycleState.SUBMITTED,
    ):
        await store.transition(MEMBER, opp_id, state, reason="test", actor="test")
    return opp_id


def test_store_satisfies_its_protocol() -> None:
    assert isinstance(InMemoryInboxStore(), InboxStore)


async def test_fixture_dms_become_inbox_events_with_alerts() -> None:
    opportunities = InMemoryOpportunityStore()
    globex = await submitted(opportunities, "Globex Systems", "g-1")
    initech = await submitted(opportunities, "Initech Labs", "i-1")
    notifier = RecordingNotifier()
    reader, source, policy, store = make_reader(opportunities=opportunities, notifier=notifier)

    report = await reader.check(MEMBER)

    assert report.status is InboxStatus.OK
    assert report.conversations == 4
    assert report.threads_opened == 3  # the sponsored row is never opened
    assert all(
        url != "https://www.linkedin.com/messaging/thread/2-U3BvbnNvcmVkLWFk/"
        for url, _ in source.requests
    )
    by_thread = {e.thread_id: e for e in report.events}
    assert set(by_thread) == {"2-R2xvYmV4LXJlY3J1aXRlcg==", "2-SW5pdGVjaC1hc3Nlc3NtZW50"}
    lena = by_thread["2-R2xvYmV4LXJlY3J1aXRlcg=="]
    assert lena.channel is InboxChannel.LINKEDIN_DM
    assert lena.classification is MessageClass.INTERVIEW
    assert lena.opportunity_id == globex
    assert lena.sender == "Lena Recruiter"
    assert [i.kind for i in lena.action_items] == [ActionItemKind.SCHEDULE_INTERVIEW]
    omar = by_thread["2-SW5pdGVjaC1hc3Nlc3NtZW50"]
    assert omar.classification is MessageClass.ASSESSMENT
    assert omar.opportunity_id == initech
    assert omar.action_items[0].platform == "hackerrank"
    assert omar.action_items[0].deadline is not None
    # Lifecycle moved (E2) and alerts went out (E6).
    lena_opp = await opportunities.get(MEMBER, globex)
    assert lena_opp is not None
    assert lena_opp.state is LifecycleState.INTERVIEW
    omar_opp = await opportunities.get(MEMBER, initech)
    assert omar_opp is not None
    assert omar_opp.state is LifecycleState.ASSESSMENT
    assert sorted(n.kind for n in notifier.sent) == [
        NotificationKind.ASSESSMENT,
        NotificationKind.INTERVIEW,
    ]
    assert all(n.dedupe_key for n in notifier.sent)
    # S1: one inbox check and one LinkedIn action per page read.
    assert policy.used[(MEMBER, BudgetKind.INBOX_CHECKS_PER_DAY, None)] == 1
    assert policy.used[(MEMBER, BudgetKind.LINKEDIN_ACTIONS_PER_DAY, None)] == 4
    assert report.actions_used == 4
    assert len(await store.events(MEMBER)) == 2


async def test_unchanged_threads_are_not_reopened_or_realerted() -> None:
    notifier = RecordingNotifier()
    reader, source, policy, _ = make_reader(notifier=notifier)
    await reader.check(MEMBER)
    reads = len(source.requests)

    second = await reader.check(MEMBER)

    assert second.unchanged == 3
    assert second.threads_opened == 0
    assert second.events == []
    assert len(source.requests) == reads + 1  # only the list page
    assert len(notifier.sent) == 2
    assert policy.used[(MEMBER, BudgetKind.LINKEDIN_ACTIONS_PER_DAY, None)] == 5


async def test_a_new_message_in_a_known_thread_is_a_new_event() -> None:
    reader, _, _, store = make_reader()
    await reader.check(MEMBER)
    pages = dict(PAGES)
    pages["/messaging/"] = pages["/messaging/"].replace(
        "Lena: Hi Asha, would you have time for an interview this week?",
        "Lena: We'd like to extend an offer!",
    )
    pages[RECRUITER] = pages[RECRUITER].replace(
        "Would you have time for an interview this week? Pick a slot here: https://calendly.com/globex-lena/30min",
        "Great news: we are pleased to offer you the role. The offer letter is attached.",
    )
    again, _, _, _ = make_reader(store=store, pages=pages)
    report = await again.check(MEMBER)
    assert [e.classification for e in report.events] == [MessageClass.OFFER]
    assert len(await store.events(MEMBER)) == 3


async def test_thread_cap_limits_linkedin_actions() -> None:
    reader, _, _, _ = make_reader(max_threads=1)
    report = await reader.check(MEMBER)
    assert report.threads_opened == 1


async def test_inbox_check_cap_and_kill_switch() -> None:
    reader, source, policy, _ = make_reader(
        policy=InMemoryPolicy(limits={BudgetKind.INBOX_CHECKS_PER_DAY: 1})
    )
    assert (await reader.check(MEMBER)).status is InboxStatus.OK
    reads = len(source.requests)
    assert (await reader.check(MEMBER)).status is InboxStatus.REFUSED
    assert len(source.requests) == reads

    killed, killed_source, killed_policy, _ = make_reader()
    await killed_policy.kill_switch.engage(member_id=MEMBER, reason="stop", actor="member:asha")
    assert (await killed.check(MEMBER)).status is InboxStatus.REFUSED
    assert killed_source.requests == []
    del policy


async def test_warning_page_pauses_and_signed_out_reports() -> None:
    warned, _, policy, _ = make_reader(pages={"/messaging/": fixture_text("linkedin_warning.html")})
    report = await warned.check(MEMBER)
    assert report.status is InboxStatus.BLOCKED
    assert await policy.paused_reason(MEMBER, ModuleName.INBOX) is PauseReason.LINKEDIN_WARNING
    assert await policy.paused_reason(MEMBER, ModuleName.APPLY) is PauseReason.LINKEDIN_WARNING
    signed_out, _, _, _ = make_reader(pages={"/messaging/": fixture_text("linkedin_login.html")})
    assert (await signed_out.check(MEMBER)).status is InboxStatus.SIGNED_OUT


async def test_linkedin_budget_running_out_mid_check() -> None:
    reader, _, _, _ = make_reader(
        policy=InMemoryPolicy(limits={BudgetKind.LINKEDIN_ACTIONS_PER_DAY: 2})
    )
    report = await reader.check(MEMBER)
    assert report.status is InboxStatus.BUDGET_EXHAUSTED
    assert report.threads_opened == 1


def notification_mail(subject: str, sender: str = "messages-noreply@linkedin.com") -> MailMessage:
    return MailMessage(
        message_id="<li-notify-1@linkedin.com>",
        from_address=sender,
        subject=subject,
        received_at=T0 - timedelta(minutes=5),
        text="Lena Recruiter: Hi Asha, would you have time for an interview this week?\n"
        "View message: https://www.linkedin.com/messaging/thread/2-R2xvYmV4LXJlY3J1aXRlcg==/",
    )


def test_linkedin_notification_mail_is_recognised_not_dropped() -> None:
    signal = parse_notification_email(notification_mail("Lena Recruiter sent you a message"))
    assert signal is not None
    assert signal.participant == "Lena Recruiter"
    assert signal.thread_url == RECRUITER
    inmail = parse_notification_email(
        notification_mail("InMail: Senior Frontend role", "inmail-hit-reply@linkedin.com")
    )
    assert inmail is not None
    assert inmail.inmail
    assert (
        parse_notification_email(
            notification_mail("Your weekly digest", "jobs-noreply@linkedin.com")
        )
        is None
    )
    assert (
        parse_notification_email(
            notification_mail("Lena sent you a message", "someone@evil.example")
        )
        is None
    )


async def test_notification_mail_is_stored_once_without_an_alert() -> None:
    notifier = RecordingNotifier()
    reader, _, _, store = make_reader(notifier=notifier)
    mail = notification_mail("Lena Recruiter sent you a message")
    event = await reader.ingest_notification(MEMBER, mail)
    assert event is not None
    assert event.channel is InboxChannel.LINKEDIN_NOTIFICATION
    assert await reader.ingest_notification(MEMBER, mail) is None
    assert notifier.sent == []
    assert len(await store.events(MEMBER)) == 1
