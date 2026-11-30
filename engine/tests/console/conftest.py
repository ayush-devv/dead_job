"""Fixtures for the console and notifier tests.

Personas are synthetic: Asha Test (member, the shared persona), Bo Test (a second
member) and Admin Test. Companies are fictional. No test touches the network.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from snoozehire.console.app import create_app
from snoozehire.console.context import ConsoleDeps
from snoozehire.console.memory import InMemoryConfigStore, InMemoryMemberDirectory
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.config import MemberInfo, MemberRole, RunMode, SnoozeHireConfig
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    Location,
    Opportunity,
    ParkInfo,
    PortalKind,
    SourceKind,
    SourceRef,
)
from snoozehire.notify.dispatcher import NotificationDispatcher
from snoozehire.notify.log import InMemoryNotificationLog
from snoozehire.profile.store import InMemoryFactBankProvider, InMemoryProfileStore
from tests.console.fakes import (
    FakeResumeImporter,
    FakeSignInLauncher,
    InMemorySecretStore,
    RecordingRunController,
    StaticHealthProbe,
)
from tests.contracts.fakes import InMemoryAuditSink, InMemoryOpportunityStore, InMemoryPolicy

LAPTOP_TOKEN = "laptop-token-for-tests-0123456789abcdef"
SESSION_SECRET = "session-secret-for-tests-0123456789abcdefghij"
LAPTOP_BASE = "http://127.0.0.1:8765"
SERVER_BASE = "https://snoozehire.example.ts.net"
LOCAL_PEER = ("127.0.0.1", 50000)

ASHA = MemberInfo(id="asha", display_name="Asha Test", tailscale_login="asha.test@example.com")
BO = MemberInfo(id="bo", display_name="Bo Test", tailscale_login="bo.test@example.com")
ADMIN = MemberInfo(
    id="admin",
    display_name="Admin Test",
    role=MemberRole.ADMIN,
    tailscale_login="admin.test@example.com",
)

_CSRF = re.compile(r'name="csrf_token" value="([^"]+)"')

_S = LifecycleState
PATHS: dict[LifecycleState, tuple[LifecycleState, ...]] = {
    _S.DISCOVERED: (),
    _S.SCREENED_ELIGIBLE: (_S.SCREENED_ELIGIBLE,),
    _S.SCREENED_SKIPPED: (_S.SCREENED_SKIPPED,),
    _S.PREPARED: (_S.SCREENED_ELIGIBLE, _S.PREPARED),
    _S.UNKNOWN: (_S.SCREENED_ELIGIBLE, _S.PREPARED, _S.UNKNOWN),
    _S.SUBMITTED: (_S.SCREENED_ELIGIBLE, _S.PREPARED, _S.SUBMITTED),
    _S.INTERVIEW: (_S.SCREENED_ELIGIBLE, _S.PREPARED, _S.SUBMITTED, _S.INTERVIEW),
    _S.OFFER: (_S.SCREENED_ELIGIBLE, _S.PREPARED, _S.SUBMITTED, _S.INTERVIEW, _S.OFFER),
    _S.REJECTED: (_S.SCREENED_ELIGIBLE, _S.PREPARED, _S.SUBMITTED, _S.REJECTED),
}
"""Valid lifecycle paths from ``discovered`` to each state used in tests."""


@dataclass
class Env:
    """Every fake behind one console instance."""

    deps: ConsoleDeps
    store: InMemoryOpportunityStore
    policy: InMemoryPolicy
    audit: InMemoryAuditSink
    secrets: InMemorySecretStore
    members: InMemoryMemberDirectory
    configs: InMemoryConfigStore
    runner: RecordingRunController
    resumes: FakeResumeImporter
    health: StaticHealthProbe
    log: InMemoryNotificationLog
    sign_in: FakeSignInLauncher
    dispatcher: NotificationDispatcher
    profiles: InMemoryProfileStore
    fact_banks: InMemoryFactBankProvider

    def actions(self) -> list[str]:
        """Audit actions recorded so far."""
        return [e.action for e in self.audit.events]


@pytest.fixture
def env(asha_config: SnoozeHireConfig) -> Env:
    """A console backed entirely by in-memory fakes."""
    store = InMemoryOpportunityStore()
    policy = InMemoryPolicy()
    audit = InMemoryAuditSink()
    secrets = InMemorySecretStore()
    members = InMemoryMemberDirectory([ASHA, BO, ADMIN])
    configs = InMemoryConfigStore([asha_config])
    runner = RecordingRunController()
    resumes = FakeResumeImporter()
    health = StaticHealthProbe()
    log = InMemoryNotificationLog()
    sign_in = FakeSignInLauncher()
    dispatcher = NotificationDispatcher(log=log, kill_switch=policy.kill_switch, audit=audit)
    profiles = InMemoryProfileStore()
    fact_banks = InMemoryFactBankProvider()
    deps = ConsoleDeps(
        store=store,
        policy=policy,
        audit=audit,
        secrets=secrets,
        members=members,
        configs=configs,
        runner=runner,
        resumes=resumes,
        health=health,
        notifications=log,
        dispatcher=dispatcher,
        sign_in=sign_in,
        profiles=profiles,
        fact_banks=fact_banks,
    )
    return Env(
        deps=deps,
        store=store,
        policy=policy,
        audit=audit,
        secrets=secrets,
        members=members,
        configs=configs,
        runner=runner,
        resumes=resumes,
        health=health,
        log=log,
        sign_in=sign_in,
        dispatcher=dispatcher,
        profiles=profiles,
        fact_banks=fact_banks,
    )


@pytest.fixture
def laptop_settings() -> ConsoleSettings:
    """Laptop mode for Asha."""
    return ConsoleSettings(
        mode=RunMode.LAPTOP,
        session_secret=SecretStr(SESSION_SECRET),
        laptop_token=SecretStr(LAPTOP_TOKEN),
        laptop_member_id="asha",
    )


@pytest.fixture
def server_settings() -> ConsoleSettings:
    """Server mode behind tailscale serve, with a noVNC template."""
    return ConsoleSettings(
        mode=RunMode.SERVER,
        session_secret=SecretStr(SESSION_SECRET),
        novnc_url_template="https://snoozehire.example.ts.net:6080/vnc.html?path=members/{member_id}",
    )


def laptop_client(app: FastAPI, *, sign_in: bool = True) -> TestClient:
    """A browser on the laptop, optionally already signed in."""
    client = TestClient(app, base_url=LAPTOP_BASE, client=LOCAL_PEER, follow_redirects=False)
    if sign_in:
        response = client.get(f"/auth?token={LAPTOP_TOKEN}")
        assert response.status_code == 303, response.text
    return client


def server_client(
    app: FastAPI, login: str | None, *, peer: tuple[str, int] = LOCAL_PEER
) -> TestClient:
    """A tailnet browser whose requests arrive through tailscale serve."""
    headers = {"Tailscale-User-Login": login} if login else {}
    return TestClient(
        app, base_url=SERVER_BASE, client=peer, headers=headers, follow_redirects=False
    )


@pytest.fixture
def laptop_app(env: Env, laptop_settings: ConsoleSettings) -> FastAPI:
    """The console app in laptop mode."""
    return create_app(env.deps, laptop_settings)


@pytest.fixture
def server_app(env: Env, server_settings: ConsoleSettings) -> FastAPI:
    """The console app in server mode."""
    return create_app(env.deps, server_settings)


@pytest.fixture
def laptop(laptop_app: FastAPI) -> Iterator[TestClient]:
    """Asha's signed-in laptop browser."""
    with laptop_client(laptop_app) as client:
        yield client


def csrf_of(client: TestClient, path: str = "/sheet") -> str:
    """Fetch ``path`` and return the CSRF token embedded in its forms."""
    response = client.get(path)
    assert response.status_code == 200, response.text
    match = _CSRF.search(response.text)
    assert match is not None, "no CSRF token on the page"
    return match.group(1)


def make_posting(
    title: str,
    company: str,
    *,
    job_id: str,
    city: str = "Pune",
    url: str | None = "https://careers.example.com/jobs/1",
) -> JobPosting:
    """A fictional posting."""
    return JobPosting(
        title=title,
        company=company,
        locations=[Location(raw=f"{city}, India", city=city, country="IN")],
        apply_route=ApplyRoute(
            kind=ApplyRouteKind.EXTERNAL_PORTAL, url=url, portal=PortalKind.GREENHOUSE
        ),
        source_refs=[SourceRef(source=SourceKind.JOBSPY, source_job_id=job_id)],
    )


async def seed_async(
    store: InMemoryOpportunityStore,
    member_id: str,
    title: str,
    company: str,
    *,
    state: LifecycleState = LifecycleState.DISCOVERED,
    parked: ParkInfo | None = None,
    city: str = "Pune",
    url: str | None = "https://careers.example.com/jobs/1",
    ats_score: float | None = None,
) -> Opportunity:
    """Create one opportunity for ``member_id`` and move it to ``state``."""
    job_id = f"{member_id}-{company}-{title}".lower().replace(" ", "-")
    result = await store.upsert_posting(
        member_id, make_posting(title, company, job_id=job_id, city=city, url=url)
    )
    opportunity = result.opportunity
    for step in PATHS[state]:
        await store.transition(member_id, opportunity.id, step, reason="test", actor="engine")
    if parked is not None:
        await store.park(member_id, opportunity.id, parked)
    current = await store.get(member_id, opportunity.id)
    assert current is not None
    if ats_score is not None:
        current = current.model_copy(update={"ats_score": ats_score})
        store._opps[(member_id, current.id)] = current  # pyright: ignore[reportPrivateUsage]
    return current


def seed(
    store: InMemoryOpportunityStore,
    member_id: str,
    title: str,
    company: str,
    *,
    state: LifecycleState = LifecycleState.DISCOVERED,
    parked: ParkInfo | None = None,
    city: str = "Pune",
    url: str | None = "https://careers.example.com/jobs/1",
    ats_score: float | None = None,
) -> Opportunity:
    """Synchronous :func:`seed_async` for TestClient tests."""
    return asyncio.run(
        seed_async(
            store,
            member_id,
            title,
            company,
            state=state,
            parked=parked,
            city=city,
            url=url,
            ats_score=ats_score,
        )
    )
