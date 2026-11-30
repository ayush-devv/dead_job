"""PV4: ``store export`` bundles everything of one member and ``store delete`` leaves
nothing of them: database rows, files under every directory spelling, evidence, the
browser profile, run directories, the laptop settings file and every secret, in the OS
keychain too. Another member's data survives (TM2).

The member ID ``asha@example.com`` is spelled ``asha@example.com`` under ``members/``
but ``asha_example.com`` under ``evidence/`` and ``browser/``; both must go.
"""

from __future__ import annotations

import asyncio
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import SecretStr
from typer.testing import CliRunner

from snoozehire.browser.evidence import EvidenceStore
from snoozehire.browser.runtime import default_profile_dir
from snoozehire.config.cli import app as config_app
from snoozehire.config.paths import member_dir, sent_log_path
from snoozehire.contracts.config import RunMode
from snoozehire.contracts.connectors import SecretRef
from snoozehire.contracts.resume import QaEntry
from snoozehire.profile.qa_bank import FileQaBankStore, QaBank
from snoozehire.spine.attempts import AttemptRecord, FileAttemptLedger
from snoozehire.store.cli import app as store_app
from snoozehire.store.db import Database
from snoozehire.store.export import export_member_data
from snoozehire.store.member_files import locate_member_files, member_spellings
from snoozehire.store.migrations import upgrade
from snoozehire.vault.accounts import PortalAccountBook
from snoozehire.vault.cli import app as vault_app
from snoozehire.vault.keyring_store import KeyringSecretStore
from tests.core.conftest import MemoryKeyring

runner = CliRunner()

ASHA = "asha@example.com"
RAVI = "ravi"
TOKEN = "sk-asha-erasure-test-0042"
PORTAL_PASSWORD = "asha-portal-pw-0042"
RAVI_TOKEN = "sk-ravi-erasure-test-0007"


def _clock() -> datetime:
    return datetime(2026, 11, 30, 10, 0, tzinfo=UTC)


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "data"
    monkeypatch.setenv("SNOOZEHIRE_DATA_DIR", str(path))
    monkeypatch.delenv("SNOOZEHIRE_DATABASE_URL", raising=False)
    monkeypatch.delenv("SNOOZEHIRE_RUNS_DIR", raising=False)
    return path


def _url(data_dir: Path) -> str:
    return f"sqlite+aiosqlite:///{(data_dir / 'snoozehire.db').resolve().as_posix()}"


async def _seed_database_and_secrets(data_dir: Path) -> None:
    db = Database.open(_url(data_dir))
    try:
        await upgrade(db)
        keychain = KeyringSecretStore()
        book = PortalAccountBook(db, keychain)
        await book.add(
            ASHA,
            "acme.wd5.myworkdayjobs.com",
            password=SecretStr(PORTAL_PASSWORD),
            email="asha.test@example.com",
        )
        await keychain.put(SecretRef(member_id=ASHA, name="mail/app_password"), SecretStr("x1"))
        # A custom name only the keychain index knows about.
        await keychain.put(SecretRef(member_id=ASHA, name="notes/extra"), SecretStr("x2"))
        await book.add(RAVI, "beta.example.org", password=SecretStr("ravi-pw"), username="ravi")
        await keychain.put(SecretRef(member_id=RAVI, name="claude/token"), SecretStr(RAVI_TOKEN))
    finally:
        await db.dispose()


def _seed_files(data_dir: Path, member: str) -> list[Path]:
    """Files written the way each module writes them; returns them."""
    members_root = data_dir / "members"
    FileQaBankStore(members_root).save(
        QaBank(member, [QaEntry(key="notice_period", question="Notice period?", answer="30 days")])
    )
    asyncio.run(
        FileAttemptLedger(members_root).save(AttemptRecord(member_id=member, opportunity_id="o-1"))
    )
    evidence = EvidenceStore(data_dir / "evidence", member, "o-1", clock=_clock)
    shot = evidence.write_screenshot(b"\x89PNG fake", "filled")
    home = member_dir(data_dir, member)
    resume = home / "imports" / "resume.pdf"
    proposal = home / "proposals" / "acme.diff"
    sent = sent_log_path(data_dir, member)
    cookies = default_profile_dir(data_dir, member) / "Default" / "Cookies"
    run = data_dir / "runs" / member / "abc123" / ".claude.json"
    for path, text in ((resume, "%PDF"), (proposal, "diff"), (sent, "{}\n"), (cookies, "c")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    run.parent.mkdir(parents=True, exist_ok=True)
    run.write_text("{}", encoding="utf-8")
    written = [resume, proposal, sent, cookies, run, Path(shot.path)]
    written += [p for p in (members_root / member).rglob("*") if p.is_file()]
    return written


def _paths_of(root: Path, member: str) -> list[Path]:
    names = member_spellings(member)
    return [p for p in root.rglob("*") if names & set(p.relative_to(root).parts)]


def test_export_bundles_and_delete_erases_everything_of_one_member(
    data_dir: Path, tmp_path: Path, memory_keyring: MemoryKeyring
) -> None:
    assert runner.invoke(store_app, ["migrate"]).exit_code == 0
    assert runner.invoke(config_app, ["init", "--member", ASHA]).exit_code == 0
    asyncio.run(_seed_database_and_secrets(data_dir))
    # A secret stored before the keychain index existed: found by its well-known name.
    memory_keyring.store[("snoozehire", f"vault://{ASHA}/claude/token")] = TOKEN
    asha_files = _seed_files(data_dir, ASHA)
    ravi_files = _seed_files(data_dir, RAVI)
    outside = tmp_path / "outside.txt"
    outside.write_text("not the member's", encoding="utf-8")
    (member_dir(data_dir, ASHA) / "link").symlink_to(outside)
    assert any("asha_example.com" in str(p) for p in asha_files)  # the spellings differ

    # ---- export: one zip with the rows, secret names only, and the member's files
    out = tmp_path / "asha-export.json"
    exported = runner.invoke(store_app, ["export", str(out), "--member", ASHA])
    assert exported.exit_code == 0, exported.output
    bundle = tmp_path / "asha-export.zip"
    assert str(bundle) in exported.output
    with zipfile.ZipFile(bundle) as archive:
        names = archive.namelist()
        database = json.loads(archive.read("database.json"))
        blobs = b"".join(archive.read(n) for n in names)
    assert [row["host"] for row in database["portal_accounts"]] == ["acme.wd5.myworkdayjobs.com"]
    secret_names = {row["name"] for row in database["secret_names"]}
    assert {"notes/extra", "mail/app_password"} <= secret_names
    assert f"files/members/{ASHA}/qa_bank.json" in names
    assert f"files/members/{ASHA}/imports/resume.pdf" in names
    assert any(n.startswith("files/evidence/asha_example.com/o-1/") for n in names)
    assert "files/config.yaml" in names
    assert not any(n.startswith(("files/browser/", "files/runs/")) for n in names)
    assert not any(RAVI in n for n in names)
    assert not any(n.endswith("/link") for n in names)  # links are never followed
    for secret in (TOKEN, PORTAL_PASSWORD, RAVI_TOKEN):
        assert secret.encode() not in blobs

    # ---- delete: nothing of the member remains, on disk or in the keychain
    assert runner.invoke(store_app, ["delete", "--member", ASHA]).exit_code == 1  # needs --yes
    deleted = runner.invoke(store_app, ["delete", "--member", ASHA, "--yes"])
    assert deleted.exit_code == 0, deleted.output
    assert "4 keychain secret(s)" in deleted.output
    assert _paths_of(data_dir, ASHA) == []
    assert not any(p.exists() for p in asha_files)
    assert not (data_dir / "config.yaml").exists()
    assert not [k for k in memory_keyring.store if ASHA in k[1]]
    assert outside.read_text(encoding="utf-8") == "not the member's"

    async def rows_left(member: str) -> dict[str, int]:
        db = Database.open(_url(data_dir))
        try:
            data = await export_member_data(db, member)
        finally:
            await db.dispose()
        return {table: len(rows) for table, rows in data.items() if rows}

    assert asyncio.run(rows_left(ASHA)) == {}
    # ---- the other member is untouched
    assert all(p.exists() for p in ravi_files)
    assert memory_keyring.store[("snoozehire", "vault://ravi/claude/token")] == RAVI_TOKEN
    assert memory_keyring.store[("snoozehire", "vault://ravi/portal/beta.example.org/password")]
    assert asyncio.run(rows_left(RAVI))["portal_accounts"] == 1


def test_server_delete_keeps_the_config_and_crypto_shreds_the_vault(
    data_dir: Path, tmp_path: Path
) -> None:
    server = ["--mode", "server"]
    assert runner.invoke(store_app, ["migrate"]).exit_code == 0
    put = runner.invoke(
        vault_app, ["put", "claude/token", "--stdin", "--member", ASHA, *server], input=TOKEN
    )
    assert put.exit_code == 0, put.output
    config = member_dir(data_dir, ASHA) / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(f"member_id: {ASHA}\n", encoding="utf-8")
    asha_files = _seed_files(data_dir, ASHA)

    exported = runner.invoke(store_app, ["export", str(tmp_path / "a.zip"), "-m", ASHA, *server])
    assert exported.exit_code == 0, exported.output
    with zipfile.ZipFile(tmp_path / "a.zip") as archive:
        database = json.loads(archive.read("database.json"))
        assert f"files/members/{ASHA}/config.yaml" in archive.namelist()
    assert database["secret_names"] == [{"name": "claude/token"}]

    deleted = runner.invoke(store_app, ["delete", "-m", ASHA, "--yes", *server])
    assert deleted.exit_code == 0, deleted.output
    assert "server member remove --purge" in deleted.output
    assert config.is_file()  # the admin removes it with the member's worker
    assert not any(p.exists() for p in asha_files if p != config)
    assert [p for p in _paths_of(data_dir, ASHA) if p not in {config, config.parent}] == []
    listed = runner.invoke(vault_app, ["list", "--member", ASHA])
    assert listed.output.strip() == ""


def test_a_directory_another_member_maps_to_is_never_touched(tmp_path: Path) -> None:
    """``a@b`` and ``a_b`` share the ``evidence/a_b`` spelling: deleting one must not
    delete the other's evidence."""
    files = locate_member_files(tmp_path, "a@b", mode=RunMode.SERVER, other_members=["a_b"])
    shared = tmp_path / "evidence" / "a_b"
    assert shared in files.shared
    assert shared not in files.data
    assert tmp_path / "members" / "a@b" in files.data


def test_delete_refuses_the_server_secrets_owner(data_dir: Path) -> None:
    del data_dir
    result = runner.invoke(store_app, ["delete", "--member", "snoozehire-server", "--yes"])
    assert result.exit_code == 2
