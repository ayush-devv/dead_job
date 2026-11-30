"""The console's profile step on the real engine (ON3, ON4, ON11, BF13, A4).

Through ``build_console`` (what ``console serve`` runs): a resume upload leaves a
contact-only profile, so discovery's screener skips every job in India for "no work
authorization recorded". After the member answers the setup wizard's profile step over
HTTP, the same job passes, the profile is a new version in the engine's own store, and
the engine's answer provider fills application questions from it.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr
from testbed.catalog import job_posting

from snoozehire.app.console import build_console
from snoozehire.config.paths import DATABASE_FILE
from snoozehire.console.app import create_app
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.config import RunMode
from snoozehire.contracts.jobs import ScreenCode
from snoozehire.contracts.resume import ContactInfo, FieldType, Profile, ScreeningQuestion
from snoozehire.store.db import Database
from snoozehire.store.migrations import upgrade
from tests.e2e.conftest import MEMBER, asha_config
from tests.mail.fakes import MemorySecretStore

pytestmark = pytest.mark.e2e

_CSRF = re.compile(r'name="csrf_token" value="([^"]+)"')
TOKEN = "laptop-token-for-e2e-tests-0123456789abcdef"
SECRET = "session-secret-for-e2e-tests-0123456789abcdefghij"


async def _migrated(data_dir: Path) -> None:
    await asyncio.to_thread(data_dir.mkdir, parents=True, exist_ok=True)
    db = Database.for_sqlite_file(data_dir / DATABASE_FILE)
    await upgrade(db)
    await db.dispose()


async def test_a_member_set_up_in_the_console_passes_the_bf13_filter(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    await _migrated(data_dir)
    settings = ConsoleSettings(
        mode=RunMode.LAPTOP,
        data_dir=data_dir,
        session_secret=SecretStr(SECRET),
        laptop_token=SecretStr(TOKEN),
        laptop_member_id=MEMBER,
    )
    console = build_console(settings, secrets=MemorySecretStore())
    engine = console.engine
    try:
        # The console edits the very stores discovery, tailoring and answers read.
        assert console.deps.profiles is engine.profiles
        assert console.deps.fact_banks is engine.fact_banks
        config = asha_config()
        await console.deps.configs.save(config)
        contact = ContactInfo(
            full_name="Asha Test", email="asha.test@example.com", city="Pune", country="IN"
        )
        await engine.profiles.save(Profile(member_id=MEMBER, version=1, contact=contact))
        posting = job_posting("backend-1", "http://acme-careers.localhost:8000")
        assert {loc.country for loc in posting.locations} == {"IN"}

        screener = await engine.modules._screener(config)  # pyright: ignore[reportPrivateUsage]
        before = screener.screen(posting)
        assert ScreenCode.WORK_AUTHORIZATION in {r.code for r in before.reasons}

        app = create_app(console.deps, settings)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765", follow_redirects=False
        ) as client:
            signed_in = await client.get(f"/auth?token={TOKEN}")
            assert signed_in.status_code == 303, signed_in.text
            page = await client.get("/setup/profile")
            assert "Jobs in IN are skipped" in page.text
            match = _CSRF.search(page.text)
            assert match is not None
            saved = await client.post(
                "/setup/profile",
                data={
                    "csrf_token": match.group(1),
                    "contact.full_name": "Asha Test",
                    "contact.email": "asha.test@example.com",
                    "contact.city": "Pune",
                    "contact.country": "IN",
                    "wa-0-country": "IN",
                    "wa-0-status": "authorized",
                    "wa-1-country": "US",
                    "wa-1-status": "needs_sponsorship",
                    "notice_period_days": "30",
                    "expected_pay.amount": "2400000",
                    "expected_pay.currency": "INR",
                    "expected_pay.interval": "year",
                },
            )
            assert saved.status_code == 303, saved.text
            assert saved.headers["location"] == "/setup/salary"
            index = await client.get("/setup")
            assert 'class="done"><a href="/setup/profile"' in index.text

        profile = await engine.profiles.latest(MEMBER)
        assert profile is not None
        assert profile.version == 2  # ON11: a new version; version 1 is kept
        assert await engine.profiles.get(MEMBER, 1) is not None

        screener = await engine.modules._screener(config)  # pyright: ignore[reportPrivateUsage]
        after = screener.screen(posting)
        assert ScreenCode.WORK_AUTHORIZATION not in {r.code for r in after.reasons}
        assert after.eligible, after.reasons

        # The tier-1 adapters' answer provider reads the same profile (ON3, BF13).
        answers = engine.answers.for_member(MEMBER)
        sponsorship = await answers.answer(
            ScreeningQuestion(
                text="Will you require visa sponsorship?",
                field_type=FieldType.RADIO,
                options=["Yes", "No"],
            ),
            country="US",
        )
        assert sponsorship is not None
        assert sponsorship.value == "Yes"
        notice = await answers.answer(
            ScreeningQuestion(
                text="What is your notice period in days?", field_type=FieldType.NUMBER
            ),
            country="IN",
        )
        assert notice is not None
        assert notice.value == 30.0
        audit = await engine.audit.list_for_member(MEMBER, action="console.setup.profile")
        assert audit, "the profile edit is audited"
        assert "2400000" not in audit[0].model_dump_json()
    finally:
        await engine.close()
