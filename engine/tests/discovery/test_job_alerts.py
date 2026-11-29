"""LinkedIn job-alert emails as a discovery source (BF21)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from snoozehire.contracts.adapters import DiscoveryStatus, SearchQuery, SourceContext
from snoozehire.contracts.connectors import MailConnector, MailMessage
from snoozehire.contracts.errors import KillSwitchEngaged
from snoozehire.contracts.jobs import ApplyRouteKind, PortalKind, SourceKind
from snoozehire.discovery.normalize import LINKEDIN_JOB_ID
from snoozehire.discovery.sources.job_alerts import (
    LINKEDIN_ALERT_SENDERS,
    JobAlertEmailSource,
    parse_linkedin_alert,
)
from tests.contracts.fakes import InMemoryPolicy
from tests.discovery.fakes import FakeMailbox
from tests.discovery.helpers import FIXTURES, NOW

ALERTS = FIXTURES / "alerts"
SENDER = LINKEDIN_ALERT_SENDERS[0]
QUERY = SearchQuery(name="alerts", keywords=["linkedin alerts"])


def _message(
    *,
    html: bool = True,
    sender: str = SENDER,
    received_days_ago: float = 0.5,
    message_id: str = "<alert-1@linkedin.example>",
) -> MailMessage:
    return MailMessage(
        message_id=message_id,
        from_address=sender,
        to=["asha.test@example.com"],
        subject="Backend Engineer II at Acme Careers Testbed and 2 more jobs",
        received_at=NOW - timedelta(days=received_days_ago),
        text=(ALERTS / "linkedin_alert.txt").read_text(encoding="utf-8"),
        html=(ALERTS / "linkedin_alert.html").read_text(encoding="utf-8") if html else None,
    )


def _ctx(policy: InMemoryPolicy | None = None) -> SourceContext:
    return SourceContext(member_id="asha", policy=policy or InMemoryPolicy(), now=NOW)


def test_parse_html_alert() -> None:
    jobs = parse_linkedin_alert(_message())
    assert [(j.job_id, j.title, j.company, j.location) for j in jobs] == [
        ("4000000001", "Backend Engineer II", "Acme Careers Testbed", "Pune, Maharashtra, India"),
        ("4000000021", "Python Developer", "Globex Labs", "Hyderabad, Telangana, India (Hybrid)"),
        ("4000000022", "Senior Recruiter", "Umbrella Talent Partners", "Pune, Maharashtra, India"),
    ]


def test_parse_plain_text_fallback() -> None:
    jobs = parse_linkedin_alert(_message(html=False))
    assert [(j.job_id, j.title, j.company, j.location) for j in jobs] == [
        ("4000000001", "Backend Engineer II", "Acme Careers Testbed", "Pune, Maharashtra, India"),
        ("4000000021", "Python Developer", "Globex Labs", "Hyderabad, Telangana, India"),
    ]


async def test_discover_reads_alerts_without_linkedin_page_loads() -> None:
    mailbox = FakeMailbox([_message()])
    assert isinstance(mailbox, MailConnector)
    policy = InMemoryPolicy()
    result = await JobAlertEmailSource(mailbox).discover(QUERY, _ctx(policy))
    assert result.status is DiscoveryStatus.OK
    assert result.actions_used == 0
    assert policy.used == {}  # no LinkedIn budget spent (BF21)
    (mail_filter,) = mailbox.filters
    assert mail_filter.since == NOW - timedelta(days=3)
    assert set(mail_filter.sender_addresses) == set(LINKEDIN_ALERT_SENDERS)
    first = result.postings[0]
    assert first.source_refs[0].source is SourceKind.JOB_ALERT_EMAIL
    assert first.source_refs[0].source_job_id == "4000000001"
    assert first.extras[LINKEDIN_JOB_ID] == "4000000001"
    assert first.apply_route.portal is PortalKind.LINKEDIN
    assert first.apply_route.kind is ApplyRouteKind.UNKNOWN
    assert first.apply_route.url == "https://www.linkedin.com/jobs/view/4000000001/"
    assert first.locations[0].city == "Pune"
    assert first.description == ""


async def test_duplicates_across_emails_are_merged() -> None:
    mailbox = FakeMailbox([_message(), _message(html=False, message_id="<alert-2@x>")])
    result = await JobAlertEmailSource(mailbox).discover(QUERY, _ctx())
    assert len(result.postings) == 3


async def test_mail_from_other_senders_is_ignored_even_if_returned() -> None:
    spoof = _message(sender="jobalerts-noreply@linkedin.example.net")
    mailbox = FakeMailbox([spoof], honour_filter=False)
    result = await JobAlertEmailSource(mailbox).discover(QUERY, _ctx())
    assert result.status is DiscoveryStatus.ZERO_RESULTS
    assert result.postings == []


async def test_old_mail_is_outside_the_window() -> None:
    mailbox = FakeMailbox([_message(received_days_ago=10)])
    result = await JobAlertEmailSource(mailbox, lookback_days=3).discover(QUERY, _ctx())
    assert result.status is DiscoveryStatus.ZERO_RESULTS


async def test_mailbox_failure_is_reported() -> None:
    mailbox = FakeMailbox(fail=ConnectionError("imap down"))
    result = await JobAlertEmailSource(mailbox).discover(QUERY, _ctx())
    assert result.status is DiscoveryStatus.ERROR
    assert "imap down" in result.detail


async def test_kill_switch_stops_mail_reads() -> None:
    policy = InMemoryPolicy()
    await policy.kill_switch.engage(member_id=None, reason="stop", actor="admin:ops")
    mailbox = FakeMailbox([_message()])
    with pytest.raises(KillSwitchEngaged):
        await JobAlertEmailSource(mailbox).discover(QUERY, _ctx(policy))
    assert mailbox.filters == []


def test_lookback_must_be_positive() -> None:
    with pytest.raises(ValueError, match="lookback"):
        JobAlertEmailSource(FakeMailbox(), lookback_days=0)
