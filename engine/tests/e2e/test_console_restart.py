"""A console restart keeps what setup saved (ON1).

The resume step's summary lived only in the console process, so after a restart the
checklist showed "Upload your resume" as not done although the fact bank was on disk.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr

from snoozehire.app.console import build_console
from snoozehire.config.paths import DATABASE_FILE
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.config import RunMode
from snoozehire.contracts.resume import ImportFormat
from snoozehire.store.db import Database
from snoozehire.store.migrations import upgrade
from tests.mail.fakes import MemorySecretStore

RESUME = Path(__file__).resolve().parents[1] / "fixtures" / "console" / "asha_test_resume.md"


def _laptop(data_dir: Path) -> ConsoleSettings:
    return ConsoleSettings(
        mode=RunMode.LAPTOP,
        data_dir=data_dir,
        session_secret=SecretStr("restart-session-secret-0123456789abcdef"),
        laptop_token=SecretStr("restart-laptop-token-0123456789abcdef"),
        laptop_member_id="local",
    )


async def test_the_resume_step_stays_done_after_a_restart(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db = Database.for_sqlite_file(data_dir / DATABASE_FILE)
    await upgrade(db)
    await db.dispose()
    secrets = MemorySecretStore()  # no Claude token: the AI step does not run

    first = build_console(_laptop(data_dir), secrets=secrets)
    try:
        assert await first.deps.resumes.latest("local") is None  # nothing uploaded yet
        imported = await first.deps.resumes.import_resume(
            "local", "asha_test_resume.md", RESUME.read_bytes(), ImportFormat.MARKDOWN
        )
    finally:
        await first.engine.close()

    second = build_console(_laptop(data_dir), secrets=secrets)  # the restart
    try:
        summary = await second.deps.resumes.latest("local")
        assert summary is not None
        assert summary.facts == imported.facts
        assert summary.skills == imported.skills
        assert summary.fact_bank_version == imported.fact_bank_version
        assert summary.format is ImportFormat.MARKDOWN
        assert not summary.ai_ran  # the page offers "Read it with AI" again
    finally:
        await second.engine.close()
