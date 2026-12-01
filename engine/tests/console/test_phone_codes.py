"""Settings for one-time codes beyond e-mail (B4, B5, SEC1, G2): the readers for codes
texted to the member's phone, and an account's authenticator setup key, which goes into
the vault only and never comes back in a page, a flash message or the audit log."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from snoozehire.console.app import create_app
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.config import PhoneCodesConfig, SnoozeHireConfig
from tests.console.conftest import Env, csrf_of, laptop_client
from tests.console.fakes import InMemoryPortalAccounts

HOST = "acme.example"
SETUP_KEY = base64.b32encode(b"12345678901234567890").decode()


@pytest.fixture
def accounts(env: Env) -> InMemoryPortalAccounts:
    return InMemoryPortalAccounts(env.secrets)


@pytest.fixture
def client(
    env: Env, accounts: InMemoryPortalAccounts, laptop_settings: ConsoleSettings
) -> TestClient:
    return laptop_client(
        create_app(dataclasses.replace(env.deps, accounts=accounts), laptop_settings)
    )


def _config(env: Env) -> SnoozeHireConfig:
    config = asyncio.run(env.configs.load("asha"))
    assert config is not None
    return config


def _use_messages_db(env: Env, path: Path) -> None:
    config = _config(env)
    codes = PhoneCodesConfig(messages_db=str(path))
    asyncio.run(env.configs.save(config.model_copy(update={"phone_codes": codes})))


def test_phone_code_readers_are_off_by_default_and_messages_is_not_touched(
    client: TestClient, env: Env, tmp_path: Path
) -> None:
    missing = tmp_path / "chat.db"
    _use_messages_db(env, missing)
    page = client.get("/settings").text
    assert 'id="phone-codes"' in page
    assert "Not readable yet" not in page
    assert "can be read" not in page
    assert not missing.exists()


def test_turning_the_iphone_reader_on_shows_whether_messages_can_be_read(
    client: TestClient, env: Env, tmp_path: Path
) -> None:
    path = tmp_path / "chat.db"
    _use_messages_db(env, path)
    saved = client.post(
        "/settings/phone-codes",
        data={"csrf_token": csrf_of(client, "/settings"), "phone.mac_messages": "on"},
    )
    assert saved.status_code == 303
    assert saved.headers["location"] == "/settings#phone-codes"
    config = _config(env)
    assert config.phone_codes.mac_messages
    assert config.phone_codes.messages_db == str(path)  # kept
    assert "Not readable yet" in client.get("/settings").text
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT)")
        db.execute(
            "CREATE TABLE message (ROWID INTEGER PRIMARY KEY, date INTEGER, text TEXT, "
            "attributedBody BLOB, handle_id INTEGER, is_from_me INTEGER)"
        )
    assert "This Mac's Messages can be read" in client.get("/settings").text
    assert "console.settings.phone_codes" in env.actions()


def test_forwarded_texts_need_a_subject_word(client: TestClient, env: Env) -> None:
    refused = client.post(
        "/settings/phone-codes",
        data={
            "csrf_token": csrf_of(client, "/settings"),
            "phone.forwarded_from": "sms-forward@phone.example",
        },
    )
    assert refused.status_code == 422
    assert "forwarded_subject" in refused.text
    assert _config(env).phone_codes.forwarded_from is None
    saved = client.post(
        "/settings/phone-codes",
        data={
            "csrf_token": csrf_of(client, "/settings"),
            "phone.forwarded_from": "sms-forward@phone.example",
            "phone.forwarded_subject": "[SMS]",
        },
    )
    assert saved.status_code == 303
    codes = _config(env).phone_codes
    assert (str(codes.forwarded_from), codes.forwarded_subject) == (
        "sms-forward@phone.example",
        "[SMS]",
    )


def _add_account(client: TestClient, **extra: str) -> None:
    response = client.post(
        "/settings/accounts",
        data={
            "csrf_token": csrf_of(client, "/settings"),
            "account.host": HOST,
            "account.email": "asha.test@example.com",
            "account.password": "Asha-Portal-Pa55!",
            **extra,
        },
    )
    assert response.status_code == 303, response.text


def test_an_authenticator_key_goes_into_the_vault_only(client: TestClient, env: Env) -> None:
    _add_account(client)
    added = client.post(
        "/settings/accounts/authenticator",
        data={
            "csrf_token": csrf_of(client, "/settings"),
            "host": HOST,
            "authenticator.key": SETUP_KEY,
        },
    )
    assert added.status_code == 303
    page = client.get("/settings").text
    assert "Saved the authenticator key" in page
    assert "Remove key" in page
    assert SETUP_KEY not in page
    stored = env.secrets.peek(f"vault://asha/portal/{HOST}/totp")
    assert stored is not None
    assert '"digits": 6' in stored
    assert env.secrets.reads == []  # the console never reads a secret back
    assert "console.portal_account.authenticator_add" in env.actions()
    assert all(SETUP_KEY not in e.model_dump_json() for e in env.audit.events)

    removed = client.post(
        "/settings/accounts/authenticator",
        data={
            "csrf_token": csrf_of(client, "/settings"),
            "host": HOST,
            "authenticator.remove": "on",
        },
    )
    assert removed.status_code == 303
    assert env.secrets.peek(f"vault://asha/portal/{HOST}/totp") is None
    assert "Removed the authenticator key" in client.get("/settings").text


def test_a_bad_key_is_refused_without_echoing_it(client: TestClient, env: Env) -> None:
    _add_account(client)
    bad = "my-secret-not-a-key!"
    client.post(
        "/settings/accounts/authenticator",
        data={"csrf_token": csrf_of(client, "/settings"), "host": HOST, "authenticator.key": bad},
    )
    page = client.get("/settings").text
    assert "was not saved" in page
    assert bad not in page
    assert env.secrets.peek(f"vault://asha/portal/{HOST}/totp") is None
    assert all(bad not in e.model_dump_json() for e in env.audit.events)


def test_the_key_can_come_with_a_new_account(client: TestClient, env: Env) -> None:
    _add_account(client, **{"account.authenticator": SETUP_KEY})
    assert env.secrets.peek(f"vault://asha/portal/{HOST}/totp") is not None
    assert SETUP_KEY not in client.get("/settings").text


def test_forwarded_texts_cannot_come_from_the_mailbox_itself(client: TestClient, env: Env) -> None:
    """Gmail does not mark mail sent to yourself as authenticated, so a forwarder that
    sends from the member's own mailbox would be skipped: the setting is refused."""
    config = _config(env)
    mail = config.mail.model_copy(update={"address": "asha.test@example.com"})
    asyncio.run(env.configs.save(config.model_copy(update={"mail": mail})))
    refused = client.post(
        "/settings/phone-codes",
        data={
            "csrf_token": csrf_of(client, "/settings"),
            "phone.forwarded_from": "Asha.Test@example.com",
            "phone.forwarded_subject": "[SMS]",
        },
    )
    assert refused.status_code == 422
    assert "another address than mail.address" in refused.text
