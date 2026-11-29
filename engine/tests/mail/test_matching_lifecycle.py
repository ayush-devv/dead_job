"""Matching mail to opportunities and email-driven lifecycle moves (E1, E2, E3, R3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from snoozehire.contracts.connectors import InboxChannel, InboxEvent, MailMessage, MessageClass
from snoozehire.contracts.jobs import LifecycleState, PortalKind
from snoozehire.mail.filters import build_job_mail_filter, company_domain, registrable_domain
from snoozehire.mail.lifecycle import (
    LifecycleRules,
    apply_event,
    mark_ghosted,
    should_transition,
    suggested_state,
)
from snoozehire.mail.matching import extract_company, match_opportunity
from tests.contracts.fakes import InMemoryOpportunityStore
from tests.mail.helpers import posting, submitted

AT = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
S = LifecycleState


def _m(
    subject: str, *, sender: str = "no-reply@greenhouse-mail.io", name: str = "", text: str = ""
) -> MailMessage:
    return MailMessage(
        message_id="<a@x>",
        from_address=sender,
        from_name=name,
        subject=subject,
        received_at=AT,
        text=text,
    )


# ---------------------------------------------------------------- company extraction


@pytest.mark.parametrize(
    ("message", "company"),
    [
        (_m("Thanks for applying to Acme Careers Testbed"), "Acme Careers Testbed"),
        (_m("Thank you for your application to Globex Labs!"), "Globex Labs"),
        (_m("Your application was sent to Initech"), "Initech"),
        (_m("Your application to Backend Engineer at Umbrella Works"), "Umbrella Works"),
        (_m("Update", sender="initech@myworkday.com"), "initech"),
        (_m("Update", sender="no-reply@greenhouse-mail.io", name="Hooli Talent Team"), "Hooli"),
        (_m("Hello", sender="priya@globex-labs.example"), "globex-labs"),
        (_m("Hello", sender="no-reply@greenhouse-mail.io"), None),
    ],
)
def test_extract_company(message: MailMessage, company: str | None) -> None:
    assert extract_company(message) == company


# ---------------------------------------------------------------- matching


async def test_match_by_company_and_title_tie_break() -> None:
    store = InMemoryOpportunityStore()
    backend = await submitted(store, "asha", posting("Globex Labs", "Backend Engineer"))
    await submitted(store, "asha", posting("Globex Labs", "Data Engineer"))
    other = await submitted(store, "asha", posting("Initech", "Backend Engineer"))
    candidates = await store.list_for_member("asha")
    message = _m(
        "Thanks for applying to Globex Labs", text="Your application for Backend Engineer is in."
    )
    assert match_opportunity(message, extract_company(message), candidates) == backend
    ambiguous = _m("Thanks for applying to Globex Labs", text="We got it.")
    assert match_opportunity(ambiguous, extract_company(ambiguous), candidates) is None
    single = _m("Thanks for applying to Initech Ltd.")
    assert match_opportunity(single, extract_company(single), candidates) == other


async def test_match_by_company_domain_and_requisition() -> None:
    store = InMemoryOpportunityStore()
    opp = await submitted(
        store,
        "asha",
        posting(
            "Umbrella Works",
            url="https://careers.umbrella-works.example/jobs/9",
            portal=PortalKind.UNKNOWN,
            requisition="R-1234",
        ),
    )
    candidates = await store.list_for_member("asha")
    by_domain = _m("Hello Asha", sender="priya@umbrella-works.example")
    assert match_opportunity(by_domain, extract_company(by_domain), candidates) == opp


async def test_not_yet_submitted_is_not_matched() -> None:
    store = InMemoryOpportunityStore()
    await submitted(store, "asha", posting("Globex Labs"), until=S.PREPARED)
    candidates = await store.list_for_member("asha")
    message = _m("Thanks for applying to Globex Labs")
    assert match_opportunity(message, extract_company(message), candidates) is None


# ---------------------------------------------------------------- filters


def test_registrable_domain() -> None:
    assert registrable_domain("careers.acme.co.uk") == "acme.co.uk"
    assert registrable_domain("jobs.initech.example") == "initech.example"


async def test_filter_includes_company_domains_not_ats_hosts() -> None:
    store = InMemoryOpportunityStore()
    own = await submitted(
        store,
        "asha",
        posting("Umbrella", url="https://jobs.umbrella.example/1", portal=PortalKind.UNKNOWN),
    )
    ats = await submitted(store, "asha", posting("Globex"))
    assert company_domain(own) == "umbrella.example"
    assert company_domain(ats) is None
    mail_filter = build_job_mail_filter(AT, [own, ats], extra_domains=["Reacher.example"])
    assert "umbrella.example" in mail_filter.sender_domains
    assert "greenhouse-mail.io" in mail_filter.sender_domains
    assert "reacher.example" in mail_filter.sender_domains
    assert "interview" in mail_filter.subject_keywords


# ---------------------------------------------------------------- lifecycle rules


@pytest.mark.parametrize(
    ("current", "target", "confidence", "expected"),
    [
        (S.SUBMITTED, S.ACKNOWLEDGED, 0.85, True),
        (S.ACKNOWLEDGED, S.INTERVIEW, 0.85, True),
        (S.INTERVIEW, S.ACKNOWLEDGED, 0.95, False),  # never backwards
        (S.SUBMITTED, S.INTERVIEW, 0.5, False),  # not confident enough
        (S.INTERVIEW, S.REJECTED, 0.9, True),
        (S.INTERVIEW, S.REJECTED, 0.7, False),  # terminal needs more
        (S.OFFER, S.REJECTED, 0.99, False),  # the member decides after an offer
        (S.PREPARED, S.ACKNOWLEDGED, 0.95, False),  # not allowed by E2
        (S.UNKNOWN, S.ACKNOWLEDGED, 0.85, True),  # resolves BF2 unknown
        (S.GHOSTED, S.INTERVIEW, 0.85, True),
    ],
)
def test_should_transition(current: S, target: S, confidence: float, expected: bool) -> None:
    assert should_transition(current, target, confidence) is expected


def test_suggested_state() -> None:
    assert suggested_state(MessageClass.REJECTION) is S.REJECTED
    assert suggested_state(MessageClass.RECRUITER_MESSAGE) is None
    assert suggested_state(None) is None


def _event(opp_id: str, cls: MessageClass, confidence: float) -> InboxEvent:
    return InboxEvent(
        member_id="asha",
        channel=InboxChannel.EMAIL,
        external_id="<e@x>",
        sender="no-reply@greenhouse-mail.io",
        subject="Update",
        received_at=AT,
        classification=cls,
        confidence=confidence,
        opportunity_id=opp_id,
        suggested_state=suggested_state(cls),
    )


async def test_apply_event_moves_and_records_actor() -> None:
    store = InMemoryOpportunityStore()
    opp = await submitted(store, "asha", posting("Globex Labs"))
    moved = await apply_event(store, _event(opp.id, MessageClass.INTERVIEW, 0.85), opp)
    assert moved is not None
    assert moved.to_state is S.INTERVIEW
    assert moved.actor == "mail"
    fresh = await store.get("asha", opp.id)
    late_ack = _event(opp.id, MessageClass.ACKNOWLEDGEMENT, 0.85)
    assert await apply_event(store, late_ack, fresh) is None  # a late acknowledgement is ignored
    history = await store.history("asha", opp.id)
    assert history[-1].to_state is S.INTERVIEW


async def test_apply_event_ignores_mismatched_or_missing() -> None:
    store = InMemoryOpportunityStore()
    opp = await submitted(store, "asha", posting("Globex Labs"))
    assert await apply_event(store, _event("other", MessageClass.INTERVIEW, 0.9), opp) is None
    assert await apply_event(store, _event(opp.id, MessageClass.INTERVIEW, 0.9), None) is None
    strict = LifecycleRules(min_confidence=0.95)
    assert (
        await apply_event(store, _event(opp.id, MessageClass.INTERVIEW, 0.9), opp, strict) is None
    )


async def test_mark_ghosted_after_silence() -> None:
    store = InMemoryOpportunityStore()
    old = await submitted(store, "asha", posting("Globex Labs"))
    recent = await submitted(store, "asha", posting("Initech"))
    assert old.applied_at is not None
    now = old.applied_at + timedelta(days=22)
    events = await mark_ghosted(
        store, "asha", now=now, last_signals={recent.id: now - timedelta(days=2)}
    )
    assert [e.opportunity_id for e in events] == [old.id]
    assert events[0].to_state is S.GHOSTED
    again = await mark_ghosted(store, "asha", now=now)
    assert [e.opportunity_id for e in again] == [recent.id]


async def test_mark_ghosted_pages_through_everything() -> None:
    store = InMemoryOpportunityStore()
    opps = [
        await submitted(store, "asha", posting(f"Company {i}", job_id=f"j{i}")) for i in range(5)
    ]
    first = opps[0].applied_at
    assert first is not None
    events = await mark_ghosted(store, "asha", now=first + timedelta(days=30), page_size=2)
    assert len(events) == 5


async def test_company_match_needs_whole_words() -> None:
    store = InMemoryOpportunityStore()
    await submitted(store, "asha", posting("Metabase Analytics"))
    candidates = await store.list_for_member("asha")
    assert match_opportunity(_m("Thanks for applying to Meta"), ["Meta"], candidates) is None
    fuller = _m("Thanks for applying to Metabase")
    assert match_opportunity(fuller, ["Metabase"], candidates) is not None
