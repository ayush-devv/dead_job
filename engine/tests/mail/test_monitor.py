"""The job-mail monitor end to end over the fake IMAP server (E2, E3, E5, M4, H7, SEC1)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from pydantic import JsonValue

from snoozehire.contracts.connectors import ActionItemKind, InboxChannel, MessageClass
from snoozehire.contracts.driver import FakeDriver, StepKind, StepResult
from snoozehire.contracts.errors import KillSwitchEngaged, ModulePaused
from snoozehire.contracts.jobs import LifecycleState, PortalKind
from snoozehire.contracts.policy import ModuleName, PauseReason
from snoozehire.mail.classifier import MailClassifier
from snoozehire.mail.monitor import InMemoryInboxEventSink, JobMailMonitor
from tests.contracts.fakes import InMemoryOpportunityStore, InMemoryPolicy
from tests.mail.conftest import NOW, ConnectorFactory
from tests.mail.fakes import FakeGmail, make_email
from tests.mail.helpers import posting, submitted

SINCE = NOW - timedelta(hours=1)


def _deliver(
    gmail: FakeGmail,
    minutes_ago: int,
    *,
    sender: str,
    subject: str,
    text: str,
    headers: dict[str, str] | None = None,
) -> None:
    message = make_email(sender=sender, subject=subject, text=text, headers=headers)
    gmail.deliver(message, received_at=NOW - timedelta(minutes=minutes_ago))


@pytest.fixture
def store() -> InMemoryOpportunityStore:
    return InMemoryOpportunityStore()


@pytest.fixture
def sink() -> InMemoryInboxEventSink:
    return InMemoryInboxEventSink()


def _monitor(
    make_connector: ConnectorFactory,
    store: InMemoryOpportunityStore,
    sink: InMemoryInboxEventSink,
    policy: InMemoryPolicy,
    driver: FakeDriver | None = None,
) -> JobMailMonitor:
    return JobMailMonitor(make_connector(), store, sink, policy, MailClassifier(driver))


async def test_monitor_tracks_lifecycle_and_action_items(
    gmail: FakeGmail,
    make_connector: ConnectorFactory,
    store: InMemoryOpportunityStore,
    sink: InMemoryInboxEventSink,
    policy: InMemoryPolicy,
) -> None:
    globex = await submitted(store, "asha", posting("Globex Labs"))
    initech = await submitted(store, "asha", posting("Initech"))
    _deliver(
        gmail,
        50,
        sender="no-reply@greenhouse-mail.io",
        subject="Thanks for applying to Globex Labs",
        text="We received your application.",
    )
    _deliver(
        gmail,
        40,
        sender="no-reply@greenhouse-mail.io",
        subject="Globex Labs: online assessment",
        text="Please complete the HackerRank test within 72 hours: https://www.hackerrank.com/tests/t1",
    )
    _deliver(
        gmail,
        30,
        sender="no-reply@greenhouse-mail.io",
        subject="Your verification code",
        text="Your verification code is 482913",
    )
    _deliver(
        gmail,
        20,
        sender="no-reply@greenhouse-mail.io",
        subject="Update on your application to Initech",
        text="Unfortunately, we have decided to move forward with other candidates.",
    )
    _deliver(
        gmail,
        10,
        sender="jobalerts-noreply@linkedin.com",
        subject="30 new jobs for you",
        text="...",
    )

    report = await _monitor(make_connector, store, sink, policy).run("asha", since=SINCE)

    assert report.fetched == 5
    assert report.skipped == 2  # the OTP mail and the job alert
    classes = [e.classification for e in report.events]
    assert classes == [
        MessageClass.ACKNOWLEDGEMENT,
        MessageClass.ASSESSMENT,
        MessageClass.REJECTION,
    ]
    assert [e.opportunity_id for e in report.events] == [globex.id, globex.id, initech.id]
    assessment = report.events[1]
    assert assessment.action_items[0].kind is ActionItemKind.CODING_ASSESSMENT
    assert assessment.action_items[0].deadline == NOW - timedelta(minutes=40) + timedelta(hours=72)
    assert assessment.action_items[0].opportunity_id == globex.id
    now_globex = await store.get("asha", globex.id)
    now_initech = await store.get("asha", initech.id)
    assert now_globex is not None
    assert now_initech is not None
    assert now_globex.state is LifecycleState.ASSESSMENT
    assert now_initech.state is LifecycleState.REJECTED
    assert [t.to_state for t in report.transitions] == [
        LifecycleState.ACKNOWLEDGED,
        LifecycleState.ASSESSMENT,
        LifecycleState.REJECTED,
    ]
    # OTP mail is never stored, and nothing was marked read (M4).
    assert all("482913" not in e.snippet for e in sink.events.values())
    assert all("verification code" not in e.subject.lower() for e in sink.events.values())
    assert all("\\Seen" not in m.flags for m in gmail.imap.folder("INBOX") or [])


async def test_second_run_deduplicates(
    gmail: FakeGmail,
    make_connector: ConnectorFactory,
    store: InMemoryOpportunityStore,
    sink: InMemoryInboxEventSink,
    policy: InMemoryPolicy,
) -> None:
    await submitted(store, "asha", posting("Globex Labs"))
    _deliver(
        gmail,
        30,
        sender="no-reply@greenhouse-mail.io",
        subject="Thanks for applying to Globex Labs",
        text="We received your application.",
    )
    monitor = _monitor(make_connector, store, sink, policy)
    first = await monitor.run("asha", since=SINCE)
    second = await monitor.run("asha", since=SINCE)
    assert len(first.events) == 1
    assert second.duplicates == 1
    assert second.events == []
    assert len(sink.events) == 1


async def test_model_only_sees_open_mail(
    gmail: FakeGmail,
    make_connector: ConnectorFactory,
    store: InMemoryOpportunityStore,
    sink: InMemoryInboxEventSink,
    policy: InMemoryPolicy,
) -> None:
    await submitted(store, "asha", posting("Globex Labs"))
    _deliver(
        gmail,
        30,
        sender="priya@globex-labs.example",
        subject="Quick chat about the Backend position?",
        text="Hi Asha, I lead the platform team and liked your background.",
    )
    _deliver(
        gmail,
        20,
        sender="no-reply@greenhouse-mail.io",
        subject="Interview invitation",
        text="We would like to invite you to an interview.",
    )
    driver = FakeDriver()
    items: list[JsonValue] = [
        {"id": "m0", "classification": "recruiter_message", "confidence": 0.9}
    ]
    driver.queue(StepResult.ok({"items": items}), kind=StepKind.CLASSIFY_MAIL)
    report = await _monitor(make_connector, store, sink, policy, driver).run("asha", since=SINCE)
    assert len(driver.calls) == 1
    messages = driver.calls[0].input["messages"]
    assert isinstance(messages, list)
    assert len(messages) == 1
    assert driver.calls[0].tools == []
    assert report.model_steps == 1
    assert [e.classification for e in report.events] == [
        MessageClass.RECRUITER_MESSAGE,
        MessageClass.INTERVIEW,
    ]
    assert report.usage.turns == 1


async def test_linkedin_notifications_channel(
    gmail: FakeGmail,
    make_connector: ConnectorFactory,
    store: InMemoryOpportunityStore,
    sink: InMemoryInboxEventSink,
    policy: InMemoryPolicy,
) -> None:
    _deliver(
        gmail,
        30,
        sender="jobs-noreply@linkedin.com",
        subject="Your application was viewed by Initech",
        text="Initech viewed your application.",
    )
    report = await _monitor(make_connector, store, sink, policy).run("asha", since=SINCE)
    assert report.events[0].channel is InboxChannel.LINKEDIN_NOTIFICATION
    assert report.events[0].classification is MessageClass.APPLICATION_VIEWED
    assert report.events[0].opportunity_id is None  # no such application: nothing guessed


async def test_kill_switch_stops_before_reading(
    gmail: FakeGmail,
    make_connector: ConnectorFactory,
    store: InMemoryOpportunityStore,
    sink: InMemoryInboxEventSink,
    policy: InMemoryPolicy,
) -> None:
    await policy.kill_switch.engage(member_id=None, reason="stop", actor="admin:test")
    with pytest.raises(KillSwitchEngaged):
        await _monitor(make_connector, store, sink, policy).run("asha", since=SINCE)
    assert gmail.imap.sessions == 0


async def test_paused_monitor_stops(
    gmail: FakeGmail,
    make_connector: ConnectorFactory,
    store: InMemoryOpportunityStore,
    sink: InMemoryInboxEventSink,
    policy: InMemoryPolicy,
) -> None:
    await policy.pause("asha", ModuleName.MONITOR, PauseReason.MANUAL)
    with pytest.raises(ModulePaused):
        await _monitor(make_connector, store, sink, policy).run("asha", since=SINCE)
    assert gmail.imap.sessions == 0


async def test_snippets_mask_codes(
    gmail: FakeGmail,
    make_connector: ConnectorFactory,
    store: InMemoryOpportunityStore,
    sink: InMemoryInboxEventSink,
    policy: InMemoryPolicy,
) -> None:
    _deliver(
        gmail,
        30,
        sender="no-reply@greenhouse-mail.io",
        subject="Online assessment invitation",
        text="Please complete the online assessment. Your access code is 7781QX.",
    )
    report = await _monitor(make_connector, store, sink, policy).run("asha", since=SINCE)
    assert report.events[0].classification is MessageClass.ASSESSMENT
    assert "7781QX" not in report.events[0].snippet


async def test_links_and_tokens_never_reach_the_model_or_the_store(
    gmail: FakeGmail,
    make_connector: ConnectorFactory,
    store: InMemoryOpportunityStore,
    sink: InMemoryInboxEventSink,
    policy: InMemoryPolicy,
) -> None:
    token = "zq81xk2m9v7c4b6n3p5r0t1y8u2w4e6a"
    _deliver(
        gmail,
        30,
        sender="no-reply@greenhouse-mail.io",
        subject="Verify your email for your application",
        text=f"Click to continue: https://boards.greenhouse.io/verify?token={token}",
    )
    _deliver(
        gmail,
        20,
        sender="priya@globex-labs.example",
        subject="About the backend position",
        text=f"Hi Asha, see the role here https://jobs.globex-labs.example/r/{token} and reply.",
    )
    driver = FakeDriver()
    items: list[JsonValue] = [
        {"id": "m1", "classification": "recruiter_message", "confidence": 0.9}
    ]
    driver.queue(StepResult.ok({"items": items}), kind=StepKind.CLASSIFY_MAIL)
    report = await _monitor(make_connector, store, sink, policy, driver).run("asha", since=SINCE)
    sent = json.dumps([call.input for call in driver.calls])
    assert driver.calls
    assert token not in sent
    assert "verify your email" not in sent.lower()
    assert report.skipped == 1  # the verification mail
    assert all(token not in e.snippet for e in sink.events.values())
    assert all(token not in e.subject for e in sink.events.values())
    assert [e.classification for e in report.events] == [MessageClass.RECRUITER_MESSAGE]


_UNSUBSCRIBE = {"List-Unsubscribe": "<https://mailing.example/unsubscribe>"}


def _model_says(*labels: tuple[str, str]) -> FakeDriver:
    driver = FakeDriver()
    items: list[JsonValue] = [
        {"id": item_id, "classification": label, "confidence": 0.9} for item_id, label in labels
    ]
    driver.queue(StepResult.ok({"items": items}), kind=StepKind.CLASSIFY_MAIL)
    return driver


async def test_bulk_mail_about_no_job_of_mine_is_kept_as_other(
    gmail: FakeGmail,
    make_connector: ConnectorFactory,
    store: InMemoryOpportunityStore,
    sink: InMemoryInboxEventSink,
    policy: InMemoryPolicy,
) -> None:
    """A course's "confirm your application" is not a to-do: stored as other (no alert,
    no move) and, being stored, never sent to the model again on the next tick."""
    await submitted(store, "asha", posting("Globex Labs"))
    _deliver(
        gmail,
        30,
        sender="hello@learn.example",
        subject="Update: Confirm your application to learn how data drives decisions",
        text="Our data programme starts soon. Seats are limited.",
        headers=_UNSUBSCRIBE,
    )
    driver = _model_says(("m0", "action_needed"))
    monitor = _monitor(make_connector, store, sink, policy, driver)
    report = await monitor.run("asha", since=SINCE)
    (event,) = report.events
    assert event.classification is MessageClass.OTHER
    assert event.action_items == []
    assert event.suggested_state is None
    again = await monitor.run("asha", since=SINCE)
    assert again.duplicates == 1
    assert again.model_steps == 0


async def test_bulk_mail_is_kept_for_an_interview_or_my_own_job(
    gmail: FakeGmail,
    make_connector: ConnectorFactory,
    store: InMemoryOpportunityStore,
    sink: InMemoryInboxEventSink,
    policy: InMemoryPolicy,
) -> None:
    mine = await submitted(
        store,
        "asha",
        posting(
            "Initech",
            url="https://careers.initech.example/jobs/7",
            portal=PortalKind.UNKNOWN,
        ),
    )
    _deliver(
        gmail,
        40,
        sender="talent@sequencer.example",
        subject="Quick chat about a Backend opportunity?",
        text="Hi Asha, would you be open to a conversation next week?",
        headers=_UNSUBSCRIBE,
    )
    _deliver(
        gmail,
        30,
        sender="no-reply@initech.example",
        subject="Next steps for your application",
        text="Please upload your transcripts to continue.",
        headers=_UNSUBSCRIBE,
    )
    driver = _model_says(("m0", "interview"), ("m1", "action_needed"))
    report = await _monitor(make_connector, store, sink, policy, driver).run("asha", since=SINCE)
    assert [e.classification for e in report.events] == [
        MessageClass.INTERVIEW,
        MessageClass.ACTION_NEEDED,
    ]
    assert report.events[1].opportunity_id == mine.id


async def test_action_needed_for_no_job_of_mine_is_not_a_to_do(
    gmail: FakeGmail,
    make_connector: ConnectorFactory,
    store: InMemoryOpportunityStore,
    sink: InMemoryInboxEventSink,
    policy: InMemoryPolicy,
) -> None:
    _deliver(
        gmail,
        30,
        sender="noreply@portal.example",
        subject="Please confirm your details for your application",
        text="Confirm your details to continue.",
    )
    _deliver(
        gmail,
        20,
        sender="no-reply@hire.lever.co",
        subject="Additional information required for your application",
        text="Additional information is required to continue.",
    )
    driver = _model_says(("m0", "action_needed"))
    report = await _monitor(make_connector, store, sink, policy, driver).run("asha", since=SINCE)
    assert [e.classification for e in report.events] == [
        MessageClass.OTHER,  # nothing of the member's: not a to-do
        MessageClass.ACTION_NEEDED,  # an ATS writes on a company's behalf: kept
    ]
    assert report.events[0].action_items == []
