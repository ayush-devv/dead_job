"""Portal accounts on the settings page (BF4, B5, SEC1, SEC4, TM2).

The member saves an existing portal account: host and login are listed, the password
goes into the vault only and never comes back in a page, a flash message or the audit
log. Each member sees and edits only their own accounts.
"""

from __future__ import annotations

import dataclasses

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from snoozehire.console.app import create_app
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.errors import SecretUnavailable
from tests.console.conftest import Env, csrf_of, laptop_client, server_client
from tests.console.fakes import InMemoryPortalAccounts

PASSWORD = "Asha-Portal-Pa55!"
HOST = "acme.wd5.myworkdayjobs.com"


@pytest.fixture
def accounts(env: Env) -> InMemoryPortalAccounts:
    return InMemoryPortalAccounts(env.secrets)


@pytest.fixture
def client(
    env: Env, accounts: InMemoryPortalAccounts, laptop_settings: ConsoleSettings
) -> TestClient:
    deps = dataclasses.replace(env.deps, accounts=accounts)
    return laptop_client(create_app(deps, laptop_settings))


def test_saving_an_account_keeps_the_password_in_the_vault_only(
    client: TestClient, env: Env, accounts: InMemoryPortalAccounts
) -> None:
    response = client.post(
        "/settings/accounts",
        data={
            "csrf_token": csrf_of(client, "/settings"),
            "account.host": f"https://{HOST}/en-US/careers/login",
            "account.email": "asha.test@example.com",
            "account.password": PASSWORD,
        },
    )
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/settings#portal-accounts"
    page = client.get("/settings").text
    assert f"<td>{HOST}</td>" in page
    assert "asha.test@example.com" in page
    assert PASSWORD not in page
    assert env.secrets.peek(f"vault://asha/portal/{HOST}/password") == PASSWORD
    assert env.secrets.reads == []  # the console never reads a secret back
    event = next(e for e in env.audit.events if e.action == "console.portal_account.add")
    assert event.target == HOST
    assert all(PASSWORD not in e.model_dump_json() for e in env.audit.events)

    removed = client.post(
        "/settings/accounts/remove",
        data={"csrf_token": csrf_of(client, "/settings"), "host": HOST},
    )
    assert removed.status_code == 303
    assert "console.portal_account.remove" in env.actions()
    assert env.secrets.peek(f"vault://asha/portal/{HOST}/password") is None
    assert f"<td>{HOST}</td>" not in client.get("/settings").text


def test_a_bad_account_is_not_saved_and_the_password_is_not_echoed(
    client: TestClient, env: Env
) -> None:
    for fields, problem in (
        ({"account.host": "not a host", "account.email": "asha.test@example.com"}, "host"),
        ({"account.host": HOST}, "e-mail address or user name"),
        ({"account.host": HOST, "account.email": "nope"}, "not valid"),
    ):
        response = client.post(
            "/settings/accounts",
            data={
                "csrf_token": csrf_of(client, "/settings"),
                "account.password": PASSWORD,
                **fields,
            },
        )
        assert response.status_code == 422
        assert problem in response.text
        assert PASSWORD not in response.text
    assert "console.portal_account.add" not in env.actions()


def test_the_form_needs_the_csrf_token(client: TestClient) -> None:
    response = client.post(
        "/settings/accounts",
        data={"account.host": HOST, "account.email": "a@example.com", "account.password": "x"},
    )
    assert response.status_code == 403


def test_without_an_account_table_the_section_is_hidden(laptop: TestClient) -> None:
    assert 'id="portal-accounts"' not in laptop.get("/settings").text


def test_members_see_only_their_own_accounts(
    env: Env, accounts: InMemoryPortalAccounts, server_settings: ConsoleSettings
) -> None:
    app: FastAPI = create_app(dataclasses.replace(env.deps, accounts=accounts), server_settings)
    with server_client(app, "asha.test@example.com") as asha:
        token = csrf_of(asha, "/settings")
        saved = asha.post(
            "/settings/accounts",
            data={
                "csrf_token": token,
                "account.host": HOST,
                "account.username": "asha_t",
                "account.password": PASSWORD,
            },
        )
        assert saved.status_code == 303
    with server_client(app, "bo.test@example.com") as bo:
        assert f"<td>{HOST}</td>" not in bo.get("/settings").text
        gone = bo.post(
            "/settings/accounts/remove",
            data={"csrf_token": csrf_of(bo, "/settings"), "host": HOST},
        )
        assert gone.status_code == 303
    assert env.secrets.peek(f"vault://asha/portal/{HOST}/password") == PASSWORD


class _RefusingVault(InMemoryPortalAccounts):
    async def remove(self, member_id: str, host: str) -> bool:
        del member_id, host
        raise SecretUnavailable("the keychain refused to delete it")


def test_a_vault_that_refuses_the_delete_keeps_the_account(
    env: Env, laptop_settings: ConsoleSettings
) -> None:
    accounts = _RefusingVault(env.secrets)
    with laptop_client(
        create_app(dataclasses.replace(env.deps, accounts=accounts), laptop_settings)
    ) as client:
        response = client.post(
            "/settings/accounts/remove",
            data={"csrf_token": csrf_of(client, "/settings"), "host": HOST},
        )
        assert response.status_code == 303
        assert "did not delete the password" in client.get("/settings").text
    assert "console.portal_account.remove" not in env.actions()
