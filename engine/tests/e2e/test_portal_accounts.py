"""Portal accounts on the wired engine (BF4, B3, B5, SEC1).

* An existing Workday account is saved on the console's settings page (``build_console``,
  over HTTP): the host and login go into the per-portal account table, the password
  straight into the vault. An engine built by ``build_engine`` on the same data then
  signs in to the Workday-shaped portal with it: the gated session reads the account
  and types the vault password itself (``fill_credential``), and the job is submitted
  exactly once. The password never reaches a page, the audit log or the evidence.
* With ``autonomy.account_creation`` on (the default since 30 November 2026), a portal
  that asks for a new account gets one (B3): the policy layer allows it once per host,
  the generated password is stored in the vault and the account in the table, so a
  fresh engine on the same database signs in with it next time. With the switch off,
  the job parks for the member instead.

The portal is the browser module's offline Workday fixture on 127.0.0.1; nothing
leaves loopback and no model runs.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from snoozehire.adapters import WorkdayAdapter, run_apply
from snoozehire.app import Engine, EngineSettings, build_engine
from snoozehire.app.console import build_console
from snoozehire.browser.session import GatedSession
from snoozehire.config import FileConfigProvider
from snoozehire.config.paths import DATABASE_FILE
from snoozehire.console.app import create_app
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.adapters import ApplyContext, ApplyJob, ApplyOutcome, ApplyStatus
from snoozehire.contracts.config import RunMode, SnoozeHireConfig
from snoozehire.contracts.driver import FakeDriver
from snoozehire.contracts.jobs import LifecycleState, ParkReason, PortalKind, ScreeningDecision
from snoozehire.contracts.policy import IdempotencyKey
from snoozehire.store.audit import SqlAuditSink
from snoozehire.store.db import Database
from snoozehire.store.migrations import upgrade
from tests.browser.conftest import ASHA_ANSWERS
from tests.browser.helpers import FixtureServer, make_job
from tests.contracts.fakes import StaticAnswerProvider
from tests.e2e.conftest import MEMBER, asha_config, browser_settings, no_sleep
from tests.mail.fakes import MemorySecretStore

pytestmark = [pytest.mark.e2e, pytest.mark.slow, pytest.mark.usefixtures("_chromium")]

PASSWORD = "Asha-Workday-Pa55!"
EMAIL = "asha.test@example.com"
HOST = "127.0.0.1"
_CSRF = re.compile(r'name="csrf_token" value="([^"]+)"')
TOKEN = "laptop-token-for-e2e-tests-0123456789abcdef"
SECRET = "session-secret-for-e2e-tests-0123456789abcdefghij"


@pytest.fixture
def site() -> Iterator[FixtureServer]:
    """The offline portal fixtures (a Workday-shaped tenant) on 127.0.0.1."""
    server = FixtureServer().start()
    try:
        yield server
    finally:
        server.stop()


async def _migrated(data_dir: Path) -> None:
    await asyncio.to_thread(data_dir.mkdir, parents=True, exist_ok=True)
    db = Database.for_sqlite_file(data_dir / DATABASE_FILE)
    await upgrade(db)
    await db.dispose()


def _engine(data_dir: Path, secrets: MemorySecretStore) -> Engine:
    """The engine as ``build_engine`` wires it, reading the member's saved config file."""
    return build_engine(
        EngineSettings(data_dir=data_dir, browser=browser_settings()),
        configs=FileConfigProvider(data_dir, mode=RunMode.LAPTOP),
        driver=FakeDriver(),
        secrets=secrets,
        mail=lambda member_id: None,
        sleeper=no_sleep,
    )


def _save_config(data_dir: Path, config: SnoozeHireConfig) -> None:
    FileConfigProvider(data_dir, mode=RunMode.LAPTOP).save(config)


async def _prepared_job(engine: Engine, url: str, tmp: Path, name: str) -> ApplyJob:
    """A stored, eligible, tailored opportunity for the Workday page (the ATS gate reads
    the chosen resume from the store, C10)."""
    folder = tmp / name
    folder.mkdir()
    # One company per job: the cross-source identity (X8) keeps them apart.
    job = make_job(
        url, folder, opportunity_id=name, portal=PortalKind.WORKDAY, company=f"Acme {name}"
    )
    created = await engine.store.upsert_posting(MEMBER, job.posting)
    opp_id = created.opportunity.id
    eligible = ScreeningDecision(eligible=True, outcome=LifecycleState.SCREENED_ELIGIBLE)
    await engine.store.record_screening(MEMBER, opp_id, eligible)
    await engine.store.record_preparation(
        MEMBER, opp_id, ats_score=95.0, resume_sha256=job.resume.sha256, fact_bank_version=1
    )
    return job.model_copy(
        update={
            "opportunity_id": opp_id,
            "idempotency_key": IdempotencyKey.for_submit(MEMBER, opp_id),
        }
    )


async def _apply(engine: Engine, job: ApplyJob) -> tuple[ApplyOutcome, str]:
    """Run the Workday adapter in a gated session from the engine's own session factory;
    returns the outcome and what the password field holds afterwards."""
    async with engine.sessions.open(job) as session:
        assert isinstance(session, GatedSession)
        ctx = ApplyContext(
            job=job,
            session=session,
            answers=StaticAnswerProvider(ASHA_ANSWERS),
            policy=engine.policy,
        )
        outcome = await run_apply(WorkdayAdapter(), ctx)
        typed = await session.page.input_value("#wd-password")
    return outcome, typed


def _evidence_text(engine: Engine, opportunity_id: str) -> str:
    folder = engine.settings.evidence_root / MEMBER / opportunity_id
    return "".join(
        p.read_bytes().decode("utf-8", "replace") for p in folder.rglob("*") if p.is_file()
    )


async def _audit_text(engine: Engine) -> str:
    events = await SqlAuditSink(engine.db).list_for_member(MEMBER, limit=500)
    return " ".join(e.model_dump_json() for e in events)


async def test_workday_signs_in_with_an_account_saved_on_the_settings_page(
    tmp_path: Path, site: FixtureServer
) -> None:
    data_dir = tmp_path / "data"
    await _migrated(data_dir)
    secrets = MemorySecretStore()
    _save_config(data_dir, asha_config(autonomy={"portal_sign_in": True}))

    # 1. The member saves their existing Workday account on the settings page.
    settings = ConsoleSettings(
        mode=RunMode.LAPTOP,
        data_dir=data_dir,
        session_secret=SecretStr(SECRET),
        laptop_token=SecretStr(TOKEN),
        laptop_member_id=MEMBER,
    )
    console = build_console(settings, secrets=secrets)
    try:
        assert console.deps.accounts is not None
        app = create_app(console.deps, settings)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765", follow_redirects=False
        ) as client:
            assert (await client.get(f"/auth?token={TOKEN}")).status_code == 303
            page = await client.get("/settings")
            assert 'id="portal-accounts"' in page.text
            match = _CSRF.search(page.text)
            assert match is not None
            saved = await client.post(
                "/settings/accounts",
                data={
                    "csrf_token": match.group(1),
                    "account.host": site.url("portals/workday/job.html"),  # a pasted link
                    "account.email": EMAIL,
                    "account.password": PASSWORD,
                },
            )
            assert saved.status_code == 303, saved.text
            listed = (await client.get("/settings")).text
            assert f"<td>{HOST}</td>" in listed
            assert PASSWORD not in listed
        stored = await console.deps.accounts.list(MEMBER)
        assert [(a.host, str(a.email), a.created_by_engine) for a in stored] == [
            (HOST, EMAIL, False)
        ]
        assert (await secrets.get(stored[0].password_ref)).get_secret_value() == PASSWORD
        assert PASSWORD not in await _audit_text(console.engine)
    finally:
        await console.engine.close()

    # 2. The engine signs in with it and submits exactly once (B5, R1).
    engine = _engine(data_dir, secrets)
    try:
        job = await _prepared_job(
            engine, site.url("portals/workday/job.html?signin=1"), tmp_path, "wd-1"
        )
        outcome, typed = await _apply(engine, job)
        assert outcome.status is ApplyStatus.SUBMITTED, outcome
        assert typed == PASSWORD  # the engine typed the vault password itself
        key = IdempotencyKey.for_submit(MEMBER, job.opportunity_id)
        assert await engine.policy.key_status(MEMBER, key) == "done"
        evidence = _evidence_text(engine, job.opportunity_id)
        assert evidence  # the step trace and pages were saved (BF3) ...
        assert PASSWORD not in evidence  # ... with the password masked (SEC1)
        assert PASSWORD not in await _audit_text(engine)
    finally:
        await engine.close()


async def test_account_creation_is_stored_and_reused(tmp_path: Path, site: FixtureServer) -> None:
    data_dir = tmp_path / "data"
    await _migrated(data_dir)
    secrets = MemorySecretStore()
    create_url = site.url("portals/workday/job.html?signin=1&create=1")

    # Account creation switched off: no account is made; the job waits (B3, B5).
    _save_config(
        data_dir, asha_config(autonomy={"portal_sign_in": True, "account_creation": False})
    )
    engine = _engine(data_dir, secrets)
    try:
        assert engine.accounts is not None
        job = await _prepared_job(engine, create_url, tmp_path, "wd-off")
        outcome, _typed = await _apply(engine, job)
        assert outcome.status is ApplyStatus.PARKED
        assert outcome.park is not None
        assert outcome.park.reason is ParkReason.SIGN_IN_REQUIRED
        assert await engine.accounts.book.list(MEMBER) == []
    finally:
        await engine.close()

    # The default (both on since 30 November 2026): one account is created, stored and
    # used to sign up (B3).
    _save_config(data_dir, asha_config())
    engine = _engine(data_dir, secrets)
    try:
        assert engine.accounts is not None
        job = await _prepared_job(engine, create_url, tmp_path, "wd-new")
        outcome, typed = await _apply(engine, job)
        assert outcome.status is ApplyStatus.SUBMITTED, outcome
        [account] = await engine.accounts.book.list(MEMBER)
        assert (account.host, str(account.email), account.created_by_engine) == (
            HOST,
            EMAIL,
            True,
        )
        assert account.confirmed  # the confirmed application confirmed the account (B3)
        generated = (await secrets.get(account.password_ref)).get_secret_value()
        assert typed == generated
        assert generated not in _evidence_text(engine, job.opportunity_id)
        created = IdempotencyKey.for_account(MEMBER, HOST)
        assert await engine.policy.key_status(MEMBER, created) == "done"
    finally:
        await engine.close()

    # A fresh engine (a restart) signs in with the stored account; nothing new is made.
    engine = _engine(data_dir, secrets)
    try:
        assert engine.accounts is not None
        found = await engine.accounts.account_for(MEMBER, HOST)
        assert found is not None
        assert found.password_ref == account.password_ref
        job = await _prepared_job(
            engine, site.url("portals/workday/job.html?signin=1"), tmp_path, "wd-again"
        )
        outcome, typed = await _apply(engine, job)
        assert outcome.status is ApplyStatus.SUBMITTED, outcome
        assert typed == generated
        assert len(await engine.accounts.book.list(MEMBER)) == 1
    finally:
        await engine.close()
