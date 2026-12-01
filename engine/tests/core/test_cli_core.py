"""The core command groups: config, store, vault, policy (G2, A2, IN4, PV4, SEC1, H7)."""

from __future__ import annotations

import asyncio
import json
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from snoozehire.cli import discover_command_groups
from snoozehire.config.cli import app as config_app
from snoozehire.policy.cli import app as policy_app
from snoozehire.store.cli import app as store_app
from snoozehire.store.db import Database
from snoozehire.store.repositories import RunLogRepository
from snoozehire.vault.cli import app as vault_app
from tests.core.conftest import MemoryKeyring

runner = CliRunner()
SECRET = "sk-asha-cli-test-0042"


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "data"
    monkeypatch.setenv("SNOOZEHIRE_DATA_DIR", str(path))
    monkeypatch.delenv("SNOOZEHIRE_DATABASE_URL", raising=False)
    return path


def test_core_groups_are_discovered() -> None:
    names = {g.name for g in discover_command_groups(strict=True)}
    assert {"config", "policy", "store", "vault"} <= names


def test_config_commands(data_dir: Path) -> None:
    result = runner.invoke(config_app, ["init", "--member", "asha"])
    assert result.exit_code == 0, result.output
    assert (data_dir / "config.yaml").exists()
    assert runner.invoke(config_app, ["init", "--member", "asha"]).exit_code == 1
    ok = runner.invoke(config_app, ["validate", "--member", "asha"])
    assert ok.exit_code == 0, ok.output
    assert "ok" in ok.output
    shown = runner.invoke(config_app, ["show", "--member", "asha"])
    assert "member_id: asha" in shown.output
    pages = runner.invoke(config_app, ["pages", "--member", "asha"])
    assert "5 result page(s)" in pages.output
    path = runner.invoke(config_app, ["path"])
    assert path.output.strip().endswith("config.yaml")


def test_config_validate_lists_problems(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("caps:\n  applications_per_day: 999\n  typo: 1\n", encoding="utf-8")
    result = runner.invoke(config_app, ["validate", str(bad)])
    assert result.exit_code == 1
    assert "caps.applications_per_day" in result.output
    assert "caps.typo: unknown key" in result.output


def test_store_commands(data_dir: Path, tmp_path: Path) -> None:
    first = runner.invoke(store_app, ["migrate"])
    assert first.exit_code == 0, first.output
    assert "migrated empty -> 0004" in first.output
    assert "already at revision 0004" in runner.invoke(store_app, ["migrate"]).output
    backup = runner.invoke(store_app, ["backup", str(tmp_path / "b.db")])
    assert backup.exit_code == 0, backup.output
    assert (tmp_path / "b.db").exists()
    out = tmp_path / "export.zip"
    exported = runner.invoke(store_app, ["export", str(out), "--member", "asha"])
    assert exported.exit_code == 0, exported.output
    with zipfile.ZipFile(out) as archive:
        assert "opportunities" in json.loads(archive.read("database.json"))
    assert runner.invoke(store_app, ["delete", "--member", "asha"]).exit_code == 1
    deleted = runner.invoke(store_app, ["delete", "--member", "asha", "--yes"])
    assert deleted.exit_code == 0, deleted.output


def test_vault_server_mode_never_prints_values(data_dir: Path) -> None:
    args = ["--member", "asha", "--mode", "server"]
    put = runner.invoke(vault_app, ["put", "claude/token", "--stdin", *args], input=SECRET + "\n")
    assert put.exit_code == 0, put.output
    assert (data_dir / "keys" / "kek.key").exists()
    found = runner.invoke(vault_app, ["exists", "claude/token", *args])
    assert found.exit_code == 0
    listed = runner.invoke(vault_app, ["list", "--member", "asha"])
    assert listed.output.strip() == "claude/token"
    runner.invoke(vault_app, ["delete", "claude/token", *args])
    assert runner.invoke(vault_app, ["exists", "claude/token", *args]).exit_code == 1
    for result in (put, found, listed):
        assert SECRET not in result.output
    bad = runner.invoke(vault_app, ["put", "Bad Name", "--stdin", *args], input="x")
    assert bad.exit_code == 2
    key = runner.invoke(vault_app, ["init-key"])
    assert "key already exists" in key.output


def test_vault_laptop_uses_the_keychain(data_dir: Path, memory_keyring: MemoryKeyring) -> None:
    del data_dir
    put = runner.invoke(vault_app, ["put", "mail/app_password", "--stdin"], input=SECRET)
    assert put.exit_code == 0, put.output
    assert memory_keyring.store == {
        ("snoozehire", "vault://local/mail/app_password"): SECRET,
        ("snoozehire", "vault-index://local"): '["mail/app_password"]',
    }


def test_policy_kill_pause_and_status(data_dir: Path) -> None:
    del data_dir
    killed = runner.invoke(policy_app, ["kill", "--reason", "going offline"])
    assert killed.exit_code == 0, killed.output
    assert "ENGAGED" in runner.invoke(policy_app, ["status"]).output
    assert runner.invoke(policy_app, ["release"]).exit_code == 0
    assert "kill switch: off" in runner.invoke(policy_app, ["status"]).output
    paused = runner.invoke(policy_app, ["pause", "apply", "--reason", "holiday"])
    assert paused.exit_code == 0, paused.output
    assert "paused: apply (manual)" in runner.invoke(policy_app, ["status"]).output
    assert runner.invoke(policy_app, ["resume", "all"]).exit_code == 0
    assert "paused: nothing" in runner.invoke(policy_app, ["status"]).output
    assert runner.invoke(policy_app, ["pause", "everything"]).exit_code == 2


def test_policy_status_shows_recent_run_reports(data_dir: Path) -> None:
    """H5/T4: ``policy status`` (the plugin's /snoozehire:status) lists recent runs."""
    assert runner.invoke(store_app, ["migrate"]).exit_code == 0
    empty = runner.invoke(policy_app, ["status"])
    assert "recent runs: none yet" in empty.output

    async def record() -> None:
        url = f"sqlite+aiosqlite:///{(data_dir / 'snoozehire.db').resolve().as_posix()}"
        db = Database.open(url)
        try:
            repo = RunLogRepository(db, "local")
            await repo.open("local:apply:20261130T173000", "apply", jobs=2)
            await repo.add_job(
                "local:apply:20261130T173000",
                "o-1",
                {"status": "submitted"},
                {"input_tokens": 900_000, "output_tokens": 12_000},
            )
            await repo.add_job(
                "local:apply:20261130T173000",
                "o-2",
                {"status": "parked", "park_reason": "needs_answer"},
                {"input_tokens": 300_000, "output_tokens": 3_000},
            )
        finally:
            await db.dispose()

    asyncio.run(record())
    shown = runner.invoke(policy_app, ["status"])
    assert shown.exit_code == 0, shown.output
    assert "recent runs:" in shown.output
    assert "apply finished: 1 applied; parked 1 (needs answer 1); 0 errors" in shown.output
    assert "tokens 1.2M in / 15k out" in shown.output
    assert "recent runs" not in runner.invoke(policy_app, ["status", "--runs", "0"]).output
