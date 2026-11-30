"""ON1: the resume is read by script + AI, and the member confirms the AI's facts.

* Through the console on the real engine (``build_console`` with a ``FakeDriver``): the
  script's facts are saved at upload; the extraction step runs tool-less on a STANDARD
  model through the metered driver, so its usage is recorded by the policy layer (T7,
  BUILD_BRIEF rule 3); the page lists the traceable facts and the refused ones with
  their reasons; only the facts the member ticks are saved, as a new version.
* The kill switch stops the AI reading before any model call (H7).
* Without a Claude token the AI cannot read at upload (the wizard asks for the token
  later); "Read it with AI" reads the kept upload once it is there.
* ``snoozehire profile import --ai`` shows the same proposal, and ``--ai --save`` stores
  exactly what it showed without asking the AI again.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr
from typer.testing import CliRunner

from snoozehire.app import Engine, EngineSettings, build_engine
from snoozehire.app.console import EngineResumeImporter, build_console
from snoozehire.app.resume_import import (
    CLAUDE_SETUP_NOTE,
    IMPORT_BUDGET_PREFIX,
    KILL_SWITCH_NOTE,
)
from snoozehire.config import StaticConfigProvider
from snoozehire.config.paths import DATABASE_FILE
from snoozehire.console.app import create_app
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.config import RunMode
from snoozehire.contracts.driver import (
    FakeDriver,
    ModelTier,
    StepKind,
    StepResult,
    StepStatus,
    Usage,
)
from snoozehire.contracts.resume import FactKind, ImportFormat
from snoozehire.driver.claude_code import TOKEN_INVALID
from snoozehire.profile import cli as profile_cli
from snoozehire.profile.ai_import import ExtractedFact, ExtractedFacts
from snoozehire.profile.readers import read_lines
from snoozehire.profile.store import FileFactBankProvider
from snoozehire.store.db import Database
from snoozehire.store.migrations import upgrade
from tests.e2e.conftest import MEMBER, asha_config, no_sleep
from tests.mail.fakes import MemorySecretStore

pytestmark = pytest.mark.e2e

_CSRF = re.compile(r'name="csrf_token" value="([^"]+)"')
TOKEN = "laptop-token-for-e2e-tests-0123456789abcdef"
SECRET = "session-secret-for-e2e-tests-0123456789abcdefghij"

RESUME = (
    "# Asha Test\n\n"
    "asha.test@example.com | Pune\n\n"
    "## Summary\n\n"
    "Backend engineer. I have used Kafka for 3 years and Terraform for 2 years.\n\n"
    "## Experience\n\n"
    "**Software Engineer, Example Corp** | Jul 2022 - Present\n\n"
    "- Built a FastAPI service handling 2,000 requests per second\n\n"
    "## Skills\n\n"
    "- Python, PostgreSQL\n"
)
USAGE = Usage(input_tokens=1_200, output_tokens=300, turns=1)


def _prose_line(tmp_path: Path) -> int:
    """The 1-based number of the prose line, as the AI step sees the resume."""
    path = tmp_path / "numbering" / "asha.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(RESUME, "utf-8")
    _, lines = read_lines(path)
    return next(n for n, ln in enumerate(lines, start=1) if "Kafka" in ln.text)


def _proposals(line: int) -> StepResult:
    """Two traceable skills and one the resume does not mention."""
    facts = ExtractedFacts(
        facts=[
            ExtractedFact(kind=FactKind.SKILL, text="Kafka", lines=[line], years=3),
            ExtractedFact(kind=FactKind.SKILL, text="Terraform", lines=[line], years=2),
            ExtractedFact(kind=FactKind.SKILL, text="Kubernetes", lines=[line], years=3),
        ]
    )
    return StepResult.ok(facts, usage=USAGE)


# --------------------------------------------------------------------------- console


async def test_console_upload_reads_with_ai_and_saves_only_ticked_facts(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db = Database.for_sqlite_file(data_dir / DATABASE_FILE)
    await upgrade(db)  # snoozehire store migrate
    await db.dispose()
    driver = FakeDriver()
    driver.queue(_proposals(_prose_line(tmp_path)), kind=StepKind.EXTRACT_RESUME)
    settings = ConsoleSettings(
        mode=RunMode.LAPTOP,
        data_dir=data_dir,
        session_secret=SecretStr(SECRET),
        laptop_token=SecretStr(TOKEN),
        laptop_member_id=MEMBER,
    )
    console = build_console(settings, secrets=MemorySecretStore(), driver=driver)
    engine = console.engine
    try:
        app = create_app(console.deps, settings)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765", follow_redirects=False
        ) as client:
            assert (await client.get(f"/auth?token={TOKEN}")).status_code == 303

            async def csrf(path: str) -> str:
                match = _CSRF.search((await client.get(path)).text)
                assert match is not None
                return match.group(1)

            uploaded = await client.post(
                "/setup/resume",
                data={"csrf_token": await csrf("/setup/resume")},
                files={"resume": ("asha.md", RESUME.encode(), "text/markdown")},
            )
            # The AI's facts wait for the member on the resume page.
            assert uploaded.status_code == 303, uploaded.text
            assert uploaded.headers["location"] == "/setup/resume"

            # The script's facts are saved; the AI's are not, yet.
            first = await engine.fact_banks.latest(MEMBER)
            assert first is not None
            assert first.version == 1
            assert not [i for i in first.items if i.id.startswith("ai-")]
            assert "Kafka" not in {i.text for i in first.items if i.kind is FactKind.SKILL}

            page = (await client.get("/setup/resume")).text
            assert "The AI also found these in your resume" in page
            for text in ("Kafka", "Terraform", "Kubernetes"):
                assert text in page
            assert "its words are not in the cited lines" in page  # Kubernetes, refused
            ids = re.findall(r'name="keep" value="([^"]+)"', page)
            assert len(ids) == 2  # Kubernetes is refused, never offered

            # Confirming is a state change: it needs the CSRF token.
            refused = await client.post("/setup/resume/confirm", data={"keep": ids})
            assert refused.status_code == 403

            confirmed = await client.post(
                "/setup/resume/confirm",
                data={"csrf_token": await csrf("/setup/resume"), "keep": ids[0], "action": "save"},
            )
            assert confirmed.status_code == 303
            assert confirmed.headers["location"] == "/setup/roles"
            after = (await client.get("/setup/resume")).text
            assert "1 more fact(s) the AI found were added" in after

        bank = await engine.fact_banks.latest(MEMBER)
        assert bank is not None
        assert bank.version == 2
        added = [i for i in bank.items if i.id.startswith("ai-")]
        assert [(i.text, i.years) for i in added] == [("Kafka", 3.0)]
        assert added[0].source.excerpt.startswith("Backend engineer. I have used Kafka")
        assert len(bank.items) == len(first.items) + 1

        # One tool-less STANDARD step, the resume lines marked as untrusted data (S3).
        [spec] = driver.calls
        assert spec.kind is StepKind.EXTRACT_RESUME
        assert spec.model_tier in {ModelTier.CHEAP, ModelTier.STANDARD}
        assert spec.tools == []
        assert spec.untrusted_keys == ["lines"]
        # Metered: the usage went through the policy layer under the import's budget.
        assert spec.opportunity_id is not None
        assert spec.opportunity_id.startswith(IMPORT_BUDGET_PREFIX)
        used = await engine.policy.usage_for(MEMBER, spec.opportunity_id)
        assert (used.turns, used.input_tokens, used.output_tokens) == (1, 1_200, 300)

        # Only counts are audited, never fact text.
        events = [
            e
            for e in await engine.audit.list_for_member(MEMBER)
            if e.action.startswith("console.resume")
        ]
        confirm = next(e for e in events if e.action == "console.resume.confirm")
        assert (confirm.details["offered"], confirm.details["kept"]) == (2, 1)
        upload = next(e for e in events if e.action == "console.resume.import")
        assert upload.details["ai_proposed"] == 2
        assert upload.details["ai_refused"] == 1
        assert "Kafka" not in str([e.details for e in events])
    finally:
        await engine.close()


# --------------------------------------------------------------------------- importer


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[tuple[Engine, FakeDriver]]:
    """An engine on SQLite with a FakeDriver and no browser or mailbox."""
    driver = FakeDriver()
    built = build_engine(
        EngineSettings(data_dir=tmp_path / "data"),
        configs=StaticConfigProvider([asha_config()]),
        driver=driver,
        sleeper=no_sleep,
    )
    await built.prepare(migrate=True)
    try:
        yield built, driver
    finally:
        await built.close()


async def test_the_kill_switch_stops_the_ai_reading(
    engine: tuple[Engine, FakeDriver], tmp_path: Path
) -> None:
    built, driver = engine
    driver.queue(_proposals(_prose_line(tmp_path)), kind=StepKind.EXTRACT_RESUME)
    await built.policy.kill_switch.engage(member_id=MEMBER, reason="test", actor="member")
    importer = EngineResumeImporter(built)
    summary = await importer.import_resume(
        MEMBER, "asha.md", RESUME.encode(), ImportFormat.MARKDOWN
    )
    assert driver.calls == []  # stopped before any model call (H7)
    assert summary.ai_note == KILL_SWITCH_NOTE
    assert not summary.ai_ran
    assert summary.ai_facts == []
    bank = await built.fact_banks.latest(MEMBER)
    assert bank is not None  # the script's facts still stand
    assert summary.facts == len(bank.items) > 0
    assert (await built.policy.usage_for(MEMBER)).turns == 0
    with pytest.raises(LookupError):
        await importer.confirm_ai(MEMBER, ["ai-skill-1"])


async def test_without_a_token_the_ai_reads_the_kept_upload_later(
    engine: tuple[Engine, FakeDriver], tmp_path: Path
) -> None:
    built, driver = engine
    driver.queue(
        StepResult.failed(StepStatus.ERROR, f"{TOKEN_INVALID}: no Claude token stored"),
        kind=StepKind.EXTRACT_RESUME,
    )
    importer = EngineResumeImporter(built)
    summary = await importer.import_resume(
        MEMBER, "asha.md", RESUME.encode(), ImportFormat.MARKDOWN
    )
    assert summary.ai_note == CLAUDE_SETUP_NOTE
    assert summary.ai_facts == []
    assert summary.fact_bank_version == 1

    # The member saved the token; "Read it with AI" reads the kept upload.
    driver.queue(_proposals(_prose_line(tmp_path)), kind=StepKind.EXTRACT_RESUME)
    again = await importer.read_with_ai(MEMBER)
    assert again.ai_ran
    assert again.ai_note == ""
    assert again.file_name == "asha.md"
    assert [f.text for f in again.ai_facts] == ["Kafka", "Terraform"]
    assert [f.text for f in again.ai_rejected] == ["Kubernetes"]
    assert again.ai_rejected[0].reason

    # Ticking nothing saves nothing.
    dropped = await importer.confirm_ai(MEMBER, [])
    assert dropped.ai_added == 0
    bank = await built.fact_banks.latest(MEMBER)
    assert bank is not None
    assert bank.version == 1
    with pytest.raises(LookupError):
        await importer.confirm_ai(MEMBER, [f.id for f in again.ai_facts])


async def test_a_broken_ai_output_keeps_the_scripts_facts(
    engine: tuple[Engine, FakeDriver],
) -> None:
    built, driver = engine
    driver.queue(StepResult.ok({"facts": "not a list"}), kind=StepKind.EXTRACT_RESUME)
    importer = EngineResumeImporter(built)
    summary = await importer.import_resume(
        MEMBER, "asha.md", RESUME.encode(), ImportFormat.MARKDOWN
    )
    assert not summary.ai_ran
    assert "did not finish" in summary.ai_note
    assert summary.fact_bank_version == 1


# --------------------------------------------------------------------------- CLI


def test_profile_import_ai_shows_then_saves_what_it_showed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    resume = tmp_path / "asha.md"
    resume.write_text(RESUME, "utf-8")
    driver = FakeDriver()
    driver.queue(_proposals(_prose_line(tmp_path)), kind=StepKind.EXTRACT_RESUME)

    def open_engine(root: Path, mode: RunMode) -> Engine:
        assert root == data_dir  # the engine's data dir, not the members root
        assert mode is RunMode.LAPTOP
        return build_engine(
            EngineSettings(data_dir=root),
            configs=StaticConfigProvider([asha_config()]),
            driver=driver,
        )

    async def migrate() -> None:
        built = open_engine(data_dir, RunMode.LAPTOP)
        await built.prepare(migrate=True)
        await built.close()

    asyncio.run(migrate())
    monkeypatch.setattr(profile_cli, "_open_engine", open_engine)
    runner = CliRunner()
    members = str(data_dir / "members")
    base = ["import", str(resume), "--member-id", MEMBER, "--data-dir", members, "--ai"]

    shown = runner.invoke(profile_cli.app, base)
    assert shown.exit_code == 0, shown.output
    assert '"Kafka"' in shown.stdout
    assert "its words are not in the cited lines" in shown.stdout  # Kubernetes
    assert asyncio.run(FileFactBankProvider(data_dir / "members").latest(MEMBER)) is None

    # --save stores what was shown, less the dropped fact, without a second model call.
    saved = runner.invoke(profile_cli.app, [*base, "--save", "--drop", "ai-skill-2"])
    assert saved.exit_code == 0, saved.output
    assert len(driver.calls) == 1
    bank = asyncio.run(FileFactBankProvider(data_dir / "members").latest(MEMBER))
    assert bank is not None
    assert [i.text for i in bank.items if i.id.startswith("ai-")] == ["Kafka"]
    assert not (data_dir / "members" / MEMBER / "imports" / "ai-proposal.json").exists()
