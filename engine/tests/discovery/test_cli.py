"""``snoozehire discovery`` commands (A2, LOC2, ON10)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from typer.testing import CliRunner

from snoozehire.cli import discover_command_groups
from snoozehire.config.paths import DATABASE_FILE
from snoozehire.contracts.jobs import LifecycleState, Opportunity, SourceKind
from snoozehire.discovery.cli import app
from snoozehire.screening.history import PRIOR_APPLIED_AT
from snoozehire.store.db import Database
from snoozehire.store.opportunities import SqlOpportunityStore
from tests.discovery.helpers import FIXTURES

runner = CliRunner()
CSV = FIXTURES / "history" / "prior_applications.csv"


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "data"
    monkeypatch.setenv("SNOOZEHIRE_DATA_DIR", str(path))
    monkeypatch.delenv("SNOOZEHIRE_DATABASE_URL", raising=False)
    return path


def _stored(data_dir: Path, member: str) -> list[Opportunity]:
    async def read() -> list[Opportunity]:
        db = Database.for_sqlite_file(data_dir / DATABASE_FILE)
        try:
            return await SqlOpportunityStore(db).list_for_member(member, limit=500)
        finally:
            await db.dispose()

    return asyncio.run(read())


def test_group_is_discovered_in_strict_mode() -> None:
    names = {g.name for g in discover_command_groups(strict=True)}
    assert "discovery" in names


def test_pages() -> None:
    result = runner.invoke(app, ["pages", "--cap", "25", "--searches", "1"])
    assert result.exit_code == 0
    assert "5 page(s) per search" in result.output


def test_locate() -> None:
    result = runner.invoke(app, ["locate", "Gurgaon, Haryana"])
    assert result.exit_code == 0
    assert "Gurugram | Haryana | IN" in result.output
    remote = runner.invoke(app, ["locate", "India (Remote)"])
    assert "remote" in remote.output
    unknown = runner.invoke(app, ["locate", "   "])
    assert unknown.exit_code == 1


def test_history_preview_csv_and_text() -> None:
    csv_result = runner.invoke(
        app, ["history", str(FIXTURES / "history" / "prior_applications.csv")]
    )
    assert csv_result.exit_code == 0
    assert (
        "Acme Careers Testbed | Backend Engineer II | 2026-10-01 | submitted" in csv_result.output
    )
    assert "3 application(s), 3 problem(s)" in csv_result.output
    text_result = runner.invoke(app, ["history", str(FIXTURES / "history" / "prior_list.txt")])
    assert text_result.exit_code == 0
    assert "4 application(s)" in text_result.output


def test_history_with_only_problems_fails(tmp_path: Path) -> None:
    bad = tmp_path / "bad.txt"
    bad.write_text("nothing useful here\n", encoding="utf-8")
    result = runner.invoke(app, ["history", str(bad)])
    assert result.exit_code == 1


def test_history_preview_stores_nothing(data_dir: Path) -> None:
    result = runner.invoke(app, ["history", str(CSV), "--member", "asha"])
    assert result.exit_code == 0, result.output
    assert "nothing is stored" in result.output
    assert not (data_dir / DATABASE_FILE).exists()


def test_history_commit_imports_into_the_store_once(data_dir: Path) -> None:
    """ON10: the CLI stores the prior applications for the member; a re-run is a no-op."""
    first = runner.invoke(app, ["history", str(CSV), "--commit", "--member", "asha"])
    assert first.exit_code == 0, first.output
    assert "imported for asha: 3 new, 0 updated, 0 unchanged" in first.output
    stored = _stored(data_dir, "asha")
    by_company = {o.posting.company: o for o in stored}
    assert set(by_company) == {"Acme Careers Testbed", "Globex Labs", "Initech Software"}
    acme = by_company["Acme Careers Testbed"]
    assert acme.state is LifecycleState.SUBMITTED
    assert [r.source for r in acme.posting.source_refs] == [SourceKind.PRIOR_HISTORY]
    assert acme.posting.extras[PRIOR_APPLIED_AT] == "2026-10-01"
    assert by_company["Globex Labs"].state is LifecycleState.REJECTED
    assert by_company["Initech Software"].state is LifecycleState.INTERVIEW
    assert _stored(data_dir, "bo") == []  # member-scoped (TM2)

    again = runner.invoke(app, ["history", str(CSV), "--commit", "--member", "asha"])
    assert again.exit_code == 0, again.output
    assert "imported for asha: 0 new, 0 updated, 3 unchanged" in again.output
    after = _stored(data_dir, "asha")
    assert sorted(o.id for o in after) == sorted(o.id for o in stored)
    assert {o.id: o.state for o in after} == {o.id: o.state for o in stored}
