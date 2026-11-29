"""Reserved member IDs and the WhatsApp number registry (TM6, TM9, E6)."""

from __future__ import annotations

import asyncio
import logging
import logging.config
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from snoozehire.console import cli as console_cli
from snoozehire.console.app import create_app
from snoozehire.console.context import ConsoleDeps
from snoozehire.console.logs import RedactTokenFilter
from snoozehire.console.memory import InMemoryConfigStore, InMemoryMemberDirectory
from snoozehire.console.numbers import ConfigRegisteredNumbers
from snoozehire.console.reserved import GLOBAL_PROBE_MEMBER, RESERVED_MEMBER_IDS, is_reserved
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.config import MemberInfo, NotifyConfig, RunMode, SnoozeHireConfig
from snoozehire.notify.whatsapp import SERVER_SECRETS_OWNER
from snoozehire.notify.whatsapp_webhook import InMemoryRegisteredNumbers
from tests.console.conftest import (
    ADMIN,
    ASHA,
    BO,
    SESSION_SECRET,
    Env,
    csrf_of,
    server_client,
)

# --------------------------------------------------------------------------- reserved IDs


def test_reserved_ids() -> None:
    assert {SERVER_SECRETS_OWNER, GLOBAL_PROBE_MEMBER} == RESERVED_MEMBER_IDS
    assert is_reserved("Snoozehire-Server")
    assert not is_reserved("asha")


@pytest.mark.parametrize("member_id", sorted(RESERVED_MEMBER_IDS))
async def test_directory_refuses_reserved_ids(member_id: str) -> None:
    with pytest.raises(ValueError, match="reserved"):
        InMemoryMemberDirectory([MemberInfo(id=member_id, display_name="X")])
    directory = InMemoryMemberDirectory()
    with pytest.raises(ValueError, match="reserved"):
        await directory.save(MemberInfo(id=member_id, display_name="X"))


@pytest.mark.parametrize("member_id", sorted(RESERVED_MEMBER_IDS))
def test_admin_cannot_create_reserved_member(server_app: FastAPI, env: Env, member_id: str) -> None:
    client = server_client(server_app, ADMIN.tailscale_login)
    token = csrf_of(client, "/admin")
    client.post(
        "/admin/members",
        data={
            "csrf_token": token,
            "id": member_id,
            "display_name": "Sneaky",
            "tailscale_login": "sneaky@example.com",
        },
    )
    assert asyncio.run(env.members.get(member_id)) is None
    assert "reserved by SnoozeHire" in client.get("/admin").text


def test_laptop_member_id_cannot_be_reserved() -> None:
    with pytest.raises(ValidationError, match="reserved"):
        ConsoleSettings(
            mode=RunMode.SERVER,
            session_secret=SecretStr(SESSION_SECRET),
            laptop_member_id=SERVER_SECRETS_OWNER,
        )


class _LeakyDirectory(InMemoryMemberDirectory):
    """A directory that (wrongly) maps a login to a reserved ID."""

    async def by_login(self, login: str) -> MemberInfo | None:
        return MemberInfo(id=SERVER_SECRETS_OWNER, display_name="Server", tailscale_login=login)


def test_reserved_principal_is_refused(env: Env, server_settings: ConsoleSettings) -> None:
    deps = ConsoleDeps(
        store=env.store,
        policy=env.policy,
        audit=env.audit,
        secrets=env.secrets,
        members=_LeakyDirectory(),
        configs=env.configs,
        runner=env.runner,
        resumes=env.resumes,
        health=env.health,
        notifications=env.log,
    )
    client = server_client(create_app(deps, server_settings), "anyone@example.com")
    assert client.get("/setup/claude").status_code == 403


# --------------------------------------------------------------------------- numbers


def _number_config(member_id: str, number: str | None) -> SnoozeHireConfig:
    return SnoozeHireConfig(member_id=member_id, notify=NotifyConfig(whatsapp_number=number))


async def test_config_registry_maps_unique_active_numbers() -> None:
    members = InMemoryMemberDirectory(
        [ASHA, BO, ADMIN, MemberInfo(id="cara", display_name="Cara Test", active=False)]
    )
    configs = InMemoryConfigStore(
        [
            _number_config("asha", "+15550100123"),
            _number_config("bo", "+15550100200"),
            _number_config("admin", "+15550100200"),
            _number_config("cara", "+15550100300"),
        ]
    )
    registry = ConfigRegisteredNumbers(members=members, configs=configs)
    assert await registry.member_for("15550100123") == "asha"
    assert await registry.member_for("+1 555 0100 123") == "asha"
    assert await registry.member_for("15550100200") is None  # shared: ambiguous
    assert sorted(await registry.holders("15550100200")) == ["admin", "bo"]
    assert await registry.member_for("15550100300") is None  # inactive member
    assert await registry.member_for("15550100999") is None
    assert await registry.member_for("") is None


async def test_in_memory_registry_treats_collisions_as_unregistered() -> None:
    registry = InMemoryRegisteredNumbers({"+15550100123": "asha", "1 555 0100 123": "bo"})
    assert await registry.member_for("15550100123") is None
    single = InMemoryRegisteredNumbers({"+15550100123": "asha", "15550100123": "asha"})
    assert await single.member_for("+15550100123") == "asha"


def test_alerts_step_refuses_a_number_another_member_holds(server_app: FastAPI, env: Env) -> None:
    asyncio.run(env.configs.save(_number_config("bo", "+15550100123")))
    client = server_client(server_app, ASHA.tailscale_login)
    token = csrf_of(client, "/setup/alerts")
    response = client.post(
        "/setup/alerts", data={"csrf_token": token, "whatsapp_number": "+1 555 0100 123"}
    )
    assert response.status_code == 422
    assert "already registered by another member" in response.text
    config = asyncio.run(env.configs.load("asha"))
    assert config is not None
    assert config.notify.whatsapp_number is None
    # Re-saving one's own number is fine.
    bo = server_client(server_app, BO.tailscale_login)
    token = csrf_of(bo, "/setup/alerts")
    ok = bo.post("/setup/alerts", data={"csrf_token": token, "whatsapp_number": "+15550100123"})
    assert ok.status_code == 303


# --------------------------------------------------------------------------- logging


@pytest.fixture
def _restore_uvicorn_loggers() -> Iterator[None]:
    names = ("uvicorn", "uvicorn.error", "uvicorn.access")
    saved = {
        n: (
            logging.getLogger(n).handlers[:],
            logging.getLogger(n).level,
            logging.getLogger(n).propagate,
        )
        for n in names
    }
    yield
    for name, (handlers, level, propagate) in saved.items():
        logger = logging.getLogger(name)
        logger.handlers = handlers
        logger.setLevel(level)
        logger.propagate = propagate


@pytest.mark.usefixtures("_restore_uvicorn_loggers")
def test_uvicorn_log_config_loads_with_redaction(capsys: pytest.CaptureFixture[str]) -> None:
    logging.config.dictConfig(console_cli.uvicorn_log_config())
    access = logging.getLogger("uvicorn.access")
    assert access.handlers
    for handler in access.handlers:
        assert any(isinstance(f, RedactTokenFilter) for f in handler.filters)
    access.info(
        '%s - "%s %s HTTP/%s" %d',
        "127.0.0.1:50000",
        "GET",
        "/auth?token=LIVE-LOOKING-TOKEN",
        "1.1",
        303,
    )
    for handler in access.handlers:
        handler.flush()
    out = capsys.readouterr()
    assert "LIVE-LOOKING-TOKEN" not in out.out + out.err
    assert "token=[redacted]" in out.out + out.err


def test_laptop_client_is_unaffected(laptop: TestClient) -> None:
    assert laptop.get("/sheet").status_code == 200
