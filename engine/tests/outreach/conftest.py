"""Shared fixtures for the outreach module tests (collector, outreach, inbox)."""

from __future__ import annotations

import random
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path
from typing import Protocol

import pytest

from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    Location,
    Opportunity,
    ScreeningDecision,
    SourceKind,
    SourceRef,
)
from snoozehire.outreach.models import (
    Contact,
    ContactSource,
    EmailVerification,
    GenuinenessResult,
    VerificationStatus,
)
from snoozehire.outreach.sender import OutreachSender
from snoozehire.outreach.settings import OutreachSettings
from snoozehire.outreach.sql_store import SqlOutreachStore
from snoozehire.outreach.store import InMemoryOutreachStore, OutreachStore
from snoozehire.store.db import Database
from tests.contracts.fakes import InMemoryAuditSink, InMemoryOpportunityStore, InMemoryPolicy
from tests.outreach.helpers import T0, FakeClock, FakeMailConnector, RecordingSleeper

MEMBER = "asha"
COMPANY = "Acme Robotics"
POSTER_EMAIL = "priya.raman@acmerobotics.example"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T0)


@pytest.fixture
def sleeper(clock: FakeClock) -> RecordingSleeper:
    return RecordingSleeper(clock)


@pytest.fixture
def policy() -> InMemoryPolicy:
    return InMemoryPolicy()


@pytest.fixture
def opportunities() -> InMemoryOpportunityStore:
    return InMemoryOpportunityStore()


@pytest.fixture(params=["memory", "sql"])
async def outreach_store(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncGenerator[OutreachStore]:
    """Every store-backed test runs on the in-memory store and on the durable SQL store
    the engine uses (O6, R1), so the two cannot drift apart."""
    if request.param == "memory":
        yield InMemoryOutreachStore()
        return
    db = Database.for_sqlite_file(tmp_path / "outreach.db")
    await db.create_all()
    try:
        yield SqlOutreachStore(db)
    finally:
        await db.dispose()


@pytest.fixture
def mail(clock: FakeClock) -> FakeMailConnector:
    return FakeMailConnector(clock=clock)


@pytest.fixture
def audit() -> InMemoryAuditSink:
    return InMemoryAuditSink()


@pytest.fixture
def settings() -> OutreachSettings:
    return OutreachSettings(campaign="default", sender_domain="example.com")


def email_posting(company: str = COMPANY, *, post_id: str = "7300000000000000001") -> JobPosting:
    """A posting from a hiring post whose author asked candidates to email them."""
    return JobPosting(
        title="Backend Engineer",
        company=company,
        locations=[Location(raw="Pune", city="Pune", country="IN")],
        description="We're hiring a backend engineer (Python). Email your resume to me.",
        apply_route=ApplyRoute(kind=ApplyRouteKind.EMAIL, url=f"mailto:{POSTER_EMAIL}"),
        source_refs=[
            SourceRef(
                source=SourceKind.LINKEDIN_POST,
                source_job_id=post_id,
                url=f"https://www.linkedin.com/feed/update/urn:li:activity:{post_id}/",
            )
        ],
    )


async def eligible_opportunity(
    store: InMemoryOpportunityStore, posting: JobPosting | None = None
) -> Opportunity:
    """Upsert ``posting`` and screen it eligible, as the spine would before outreach."""
    result = await store.upsert_posting(MEMBER, posting or email_posting())
    decision = ScreeningDecision(eligible=True, outcome=LifecycleState.SCREENED_ELIGIBLE)
    return await store.record_screening(MEMBER, result.opportunity.id, decision)


def verified_contact(
    opportunity_id: str,
    *,
    email: str = POSTER_EMAIL,
    company: str = COMPANY,
    status: VerificationStatus = VerificationStatus.VERIFIED,
    genuine: bool = True,
    member_id: str = MEMBER,
) -> Contact:
    """A contact that passed verification (O1) and the genuineness check (O2)."""
    contact = Contact.create(
        member_id=member_id,
        email=email,
        company=company,
        source=ContactSource.POST,
        name="Priya Raman",
        opportunity_id=opportunity_id,
    )
    return contact.model_copy(
        update={
            "verification": EmailVerification(email=email, status=status, reachable="safe"),
            "genuineness": GenuinenessResult(
                passed=genuine, company_match=genuine, domain_match=genuine
            ),
        }
    )


class SenderFactory(Protocol):
    """Builds a sender wired to the shared fakes, with optional replacements."""

    def __call__(
        self,
        *,
        settings: OutreachSettings | None = None,
        mail: FakeMailConnector | None = None,
        with_opportunities: bool = True,
    ) -> OutreachSender: ...


@pytest.fixture
def make_sender(
    policy: InMemoryPolicy,
    outreach_store: OutreachStore,
    mail: FakeMailConnector,
    settings: OutreachSettings,
    opportunities: InMemoryOpportunityStore,
    audit: InMemoryAuditSink,
    clock: FakeClock,
    sleeper: RecordingSleeper,
) -> SenderFactory:
    """Build a sender wired to the shared fakes."""

    def factory(
        *,
        settings: OutreachSettings | None = settings,
        mail: FakeMailConnector | None = mail,
        with_opportunities: bool = True,
    ) -> OutreachSender:
        return OutreachSender(
            policy=policy,
            store=outreach_store,
            mail=mail or FakeMailConnector(clock=clock),
            settings=settings or OutreachSettings(campaign="default", sender_domain="example.com"),
            opportunities=opportunities if with_opportunities else None,
            audit=audit,
            clock=clock,
            sleeper=sleeper,
            rng=random.Random(7),  # noqa: S311 - deterministic test jitter
        )

    return factory


type Setup = Callable[[], Awaitable[tuple[Opportunity, Contact]]]


@pytest.fixture
def setup_contact(opportunities: InMemoryOpportunityStore, outreach_store: OutreachStore) -> Setup:
    """Create an eligible email opportunity and its verified, genuine contact."""

    async def run() -> tuple[Opportunity, Contact]:
        opp = await eligible_opportunity(opportunities)
        contact = await outreach_store.upsert_contact(verified_contact(opp.id))
        return opp, contact

    return run
