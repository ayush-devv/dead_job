"""The per-portal account table (BF4, B5, SEC1): ``PortalAccountBook`` and
``snoozehire vault account add / list / remove``. Passwords go into the vault only and
are never printed."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from pydantic import SecretStr
from typer.testing import CliRunner

from snoozehire.config.runtime import Runtime
from snoozehire.contracts.config import RunMode
from snoozehire.contracts.connectors import PortalAccount, SecretRef
from snoozehire.store.db import Database
from snoozehire.vault import open_secret_store
from snoozehire.vault.accounts import PortalAccountBook, account_host, host_covers
from snoozehire.vault.cli import app as vault_app
from tests.spine.fakes import MemorySecretStore

runner = CliRunner()
PASSWORD = "Asha-Portal-Pa55!"
EMAIL = "asha.test@example.com"


def test_account_hosts_are_normalised() -> None:
    assert account_host("Acme.WD5.MyWorkdayJobs.com") == "acme.wd5.myworkdayjobs.com"
    assert (
        account_host("https://acme.wd5.myworkdayjobs.com/en-US/careers/login?x=1")
        == "acme.wd5.myworkdayjobs.com"
    )
    assert account_host("acme.wd5.myworkdayjobs.com:443/") == "acme.wd5.myworkdayjobs.com"
    for bad in ("", "not a host", "https://", "acme..com"):
        with pytest.raises(ValueError, match="host"):
            account_host(bad)
    assert host_covers("myworkdayjobs.com", "acme.wd5.myworkdayjobs.com")
    assert host_covers("acme.wd5.myworkdayjobs.com", "ACME.wd5.myworkdayjobs.com")
    assert not host_covers("acme.wd5.myworkdayjobs.com", "evilacme.wd5.myworkdayjobs.com")
    assert not host_covers("wd5.myworkdayjobs.com", "myworkdayjobs.com")


async def test_the_book_stores_finds_and_removes_accounts(db: Database) -> None:
    secrets = MemorySecretStore()
    book = PortalAccountBook(db, secrets)
    tenant = await book.add(
        "asha",
        "https://acme.wd5.myworkdayjobs.com/login",
        password=SecretStr(PASSWORD),
        email=EMAIL,
    )
    assert tenant.host == "acme.wd5.myworkdayjobs.com"
    assert tenant.password_ref == SecretRef(
        member_id="asha", name="portal/acme.wd5.myworkdayjobs.com/password"
    )
    assert (await secrets.get(tenant.password_ref)).get_secret_value() == PASSWORD
    await book.add("asha", "myworkdayjobs.com", password=SecretStr("other"), username="asha_t")

    # The closest account wins; a parent-domain account serves the other tenants.
    found = await book.find("asha", "acme.wd5.myworkdayjobs.com")
    assert found is not None
    assert found.host == "acme.wd5.myworkdayjobs.com"
    parent = await book.find("asha", "globex.wd1.myworkdayjobs.com")
    assert parent is not None
    assert parent.host == "myworkdayjobs.com"
    assert await book.find("asha", "boards.greenhouse.io") is None
    assert await book.find("bob", "acme.wd5.myworkdayjobs.com") is None  # TM2

    assert [a.host for a in await book.list("asha")] == [
        "acme.wd5.myworkdayjobs.com",
        "myworkdayjobs.com",
    ]
    assert await book.remove("asha", "acme.wd5.myworkdayjobs.com")
    assert not await secrets.exists(tenant.password_ref)
    assert not await book.remove("asha", "acme.wd5.myworkdayjobs.com")
    assert [a.host for a in await book.list("asha")] == ["myworkdayjobs.com"]


async def test_an_engine_made_account_waits_for_the_site_to_confirm_it(db: Database) -> None:
    """B3: an account the engine made up is kept (never a new password next time) but
    marked unconfirmed until the site confirms it; the member's own count as confirmed."""
    secrets = MemorySecretStore()
    book = PortalAccountBook(db, secrets)
    mine = await book.add(
        "asha", "acme.wd5.myworkdayjobs.com", password=SecretStr(PASSWORD), email=EMAIL
    )
    assert mine.confirmed
    ref = SecretRef(member_id="asha", name="portal/careers.globex.example/password")
    await secrets.put(ref, SecretStr("generated-Pa55!"))
    made = PortalAccount(
        member_id="asha",
        host="careers.globex.example",
        email=EMAIL,
        password_ref=ref,
        created_by_engine=True,
        confirmed=False,
    )
    await book.save(made)
    stored = await book.find("asha", "careers.globex.example")
    assert stored is not None
    assert not stored.confirmed
    assert await book.confirm("asha", "careers.globex.example")
    assert not await book.confirm("asha", "careers.globex.example")  # already
    assert not await book.confirm("asha", "boards.greenhouse.io")  # none
    again = await book.find("asha", "careers.globex.example")
    assert again is not None
    assert again.confirmed
    assert again.password_ref == ref


async def test_the_book_refuses_incomplete_accounts(db: Database) -> None:
    book = PortalAccountBook(db, MemorySecretStore())
    with pytest.raises(ValueError, match="password"):
        await book.add("asha", "acme.example", password=SecretStr(""), email=EMAIL)
    with pytest.raises(ValueError, match="e-mail address or user name"):
        await book.add("asha", "acme.example", password=SecretStr(PASSWORD))
    with pytest.raises(ValueError, match="host"):
        await book.add("asha", "not a host", password=SecretStr(PASSWORD), email=EMAIL)
    assert await book.list("asha") == []


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "data"
    monkeypatch.setenv("SNOOZEHIRE_DATA_DIR", str(path))
    monkeypatch.delenv("SNOOZEHIRE_DATABASE_URL", raising=False)
    return path


async def _stored_password(data_dir: Path, ref: SecretRef) -> str:
    runtime = Runtime.create(data_dir, RunMode.SERVER)
    db = Database.open(runtime.database_url())
    try:
        store = open_secret_store(RunMode.SERVER, db=db, kek_file=runtime.kek_file)
        return (await store.get(ref)).get_secret_value()
    finally:
        await db.dispose()


def test_vault_account_commands_never_print_the_password(data_dir: Path) -> None:
    args = ["--member", "asha", "--mode", "server"]
    added = runner.invoke(
        vault_app,
        [
            "account",
            "add",
            "https://acme.wd5.myworkdayjobs.com/en-US/careers",
            "--email",
            EMAIL,
            "--stdin",
            *args,
        ],
        input=PASSWORD + "\n",
    )
    assert added.exit_code == 0, added.output
    assert "acme.wd5.myworkdayjobs.com" in added.output
    listed = runner.invoke(vault_app, ["account", "list", *args])
    assert listed.exit_code == 0, listed.output
    assert listed.output.strip().split("\t") == [
        "acme.wd5.myworkdayjobs.com",
        EMAIL,
        "added by you",
    ]
    for result in (added, listed):
        assert PASSWORD not in result.output
    ref = SecretRef(member_id="asha", name="portal/acme.wd5.myworkdayjobs.com/password")
    assert asyncio.run(_stored_password(data_dir, ref)) == PASSWORD

    removed = runner.invoke(vault_app, ["account", "remove", "acme.wd5.myworkdayjobs.com", *args])
    assert removed.exit_code == 0, removed.output
    assert runner.invoke(vault_app, ["account", "list", *args]).output.strip() == ""
    gone = runner.invoke(vault_app, ["account", "remove", "acme.wd5.myworkdayjobs.com", *args])
    assert gone.exit_code == 1


def test_vault_account_add_validates_its_input(data_dir: Path) -> None:
    del data_dir
    args = ["--member", "asha", "--mode", "server"]
    no_login = runner.invoke(
        vault_app, ["account", "add", "acme.example", "--stdin", *args], input="x"
    )
    assert no_login.exit_code == 2
    bad_host = runner.invoke(
        vault_app, ["account", "add", "not a host", "--email", EMAIL, "--stdin", *args], input="x"
    )
    assert bad_host.exit_code == 2
    bad_email = runner.invoke(
        vault_app,
        ["account", "add", "acme.example", "--email", "nope", "--stdin", *args],
        input=PASSWORD,
    )
    assert bad_email.exit_code == 2
    assert PASSWORD not in bad_email.output


async def test_an_accounts_authenticator_key_is_opt_in_and_goes_with_it(db: Database) -> None:
    """B5: the member may keep an account's authenticator setup key; it is stored with
    all its parameters, never for an unknown account, and removed with the account."""
    secrets = MemorySecretStore()
    book = PortalAccountBook(db, secrets)
    key = "GEZD GNBV GY3T QOJQ GEZD GNBV GY3T QOJQ"  # RFC 6238's SHA-1 test seed
    with pytest.raises(ValueError, match="no portal account"):
        await book.set_authenticator("asha", "acme.example", key)
    await book.add("asha", "acme.example", password=SecretStr(PASSWORD), email=EMAIL)
    with pytest.raises(ValueError, match="not an authenticator setup key") as bad:
        await book.set_authenticator("asha", "acme.example", "not-a-key!")
    assert "not-a-key" not in str(bad.value)
    assert not await book.has_authenticator("asha", "acme.example")

    await book.set_authenticator("asha", "acme.example", key)
    assert await book.has_authenticator("asha", "acme.example")
    stored = await secrets.get(SecretRef(member_id="asha", name="portal/acme.example/totp"))
    assert '"digits": 6' in stored.get_secret_value()

    assert await book.remove("asha", "acme.example")
    assert not await book.has_authenticator("asha", "acme.example")
    assert not await book.remove_authenticator("asha", "acme.example")
