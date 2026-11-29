"""Admin page: members, aggregate run health, global kill switch; never private data or
secrets (TM6, H7, SEC4)."""

from __future__ import annotations

import asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from snoozehire.contracts.config import MemberRole
from snoozehire.contracts.connectors import ConnectorHealth, SecretRef
from snoozehire.contracts.jobs import LifecycleState, ParkInfo, ParkReason
from snoozehire.contracts.policy import ModuleName, PauseReason
from tests.console.conftest import ADMIN, ASHA, Env, csrf_of, seed, server_client


def _admin(app: FastAPI) -> TestClient:
    return server_client(app, ADMIN.tailscale_login)


def test_admin_sees_counts_not_private_data(server_app: FastAPI, env: Env) -> None:
    seed(
        env.store,
        "asha",
        "Private Role Title",
        "Private Company Testbed",
        state=LifecycleState.SUBMITTED,
    )
    seed(
        env.store,
        "asha",
        "Another Private Role",
        "Private Company Testbed",
        parked=ParkInfo(reason=ParkReason.CAPTCHA, detail="private detail"),
    )
    asyncio.run(
        env.secrets.put(
            SecretRef(member_id="asha", name="claude/token"), SecretStr("tok-SECRET-123")
        )
    )
    asyncio.run(env.policy.pause("asha", ModuleName.OUTREACH, PauseReason.BOUNCE_THRESHOLD))
    env.health._server = [ConnectorHealth(name="database", ok=True, detail="sqlite ok")]  # pyright: ignore[reportPrivateUsage]
    page = _admin(server_app).get("/admin").text
    assert "Asha Test" in page
    assert "Bo Test" in page
    assert "paused: outreach" in page
    assert "1 applied, 1 parked" in page
    assert "database" in page
    assert "sqlite ok" in page
    for private in (
        "Private Role Title",
        "Private Company Testbed",
        "private detail",
        "tok-SECRET-123",
    ):
        assert private not in page
    assert env.secrets.reads == []


def test_add_member_and_audit(server_app: FastAPI, env: Env) -> None:
    client = _admin(server_app)
    token = csrf_of(client, "/admin")
    response = client.post(
        "/admin/members",
        data={
            "csrf_token": token,
            "id": "cara",
            "display_name": "Cara Test",
            "role": "member",
            "tailscale_login": "cara.test@example.com",
        },
    )
    assert response.status_code == 303
    member = asyncio.run(env.members.get("cara"))
    assert member is not None
    assert member.active
    assert member.role is MemberRole.MEMBER
    event = next(e for e in env.audit.events if e.action == "console.admin.member_saved")
    assert event.actor == "admin:admin"
    assert event.member_id == "cara"
    cara = server_client(server_app, "cara.test@example.com")
    assert cara.get("/sheet").status_code == 200


def test_add_member_rejects_bad_id_and_duplicate_login(server_app: FastAPI, env: Env) -> None:
    client = _admin(server_app)
    token = csrf_of(client, "/admin")
    client.post("/admin/members", data={"csrf_token": token, "id": "../etc", "display_name": "X"})
    assert asyncio.run(env.members.get("../etc")) is None
    client.post(
        "/admin/members",
        data={
            "csrf_token": token,
            "id": "dup",
            "display_name": "Dup",
            "tailscale_login": ASHA.tailscale_login or "",
        },
    )
    assert asyncio.run(env.members.get("dup")) is None
    assert "already belongs" in client.get("/admin").text


def test_deactivate_member_blocks_sign_in(server_app: FastAPI, env: Env) -> None:
    client = _admin(server_app)
    token = csrf_of(client, "/admin")
    response = client.post("/admin/members/asha/active", data={"csrf_token": token})
    assert response.status_code == 303
    member = asyncio.run(env.members.get("asha"))
    assert member is not None
    assert not member.active
    assert server_client(server_app, ASHA.tailscale_login).get("/sheet").status_code == 403
    client.post("/admin/members/asha/active", data={"csrf_token": token, "active": "on"})
    assert server_client(server_app, ASHA.tailscale_login).get("/sheet").status_code == 200


def test_admin_cannot_lock_themselves_out(server_app: FastAPI, env: Env) -> None:
    client = _admin(server_app)
    token = csrf_of(client, "/admin")
    client.post("/admin/members/admin/active", data={"csrf_token": token})
    client.post(
        "/admin/members",
        data={"csrf_token": token, "id": "admin", "display_name": "Admin Test", "role": "member"},
    )
    member = asyncio.run(env.members.get("admin"))
    assert member is not None
    assert member.active
    assert member.role is MemberRole.ADMIN


def test_unknown_member_toggle_is_404(server_app: FastAPI) -> None:
    client = _admin(server_app)
    token = csrf_of(client, "/admin")
    assert client.post("/admin/members/ghost/active", data={"csrf_token": token}).status_code == 404


def test_global_kill_switch_stops_every_member(server_app: FastAPI, env: Env) -> None:
    client = _admin(server_app)
    token = csrf_of(client, "/admin")
    client.post(
        "/admin/kill-switch", data={"csrf_token": token, "action": "engage", "reason": "incident"}
    )
    for member in ("asha", "bo", "admin"):
        assert asyncio.run(env.policy.kill_switch.is_engaged(member))
    assert "Release for everyone" in client.get("/admin").text
    event = next(e for e in env.audit.events if e.action == "console.admin.kill_switch.engage")
    assert event.member_id is None
    assert event.reason == "incident"
    token = csrf_of(client, "/admin")
    client.post("/admin/kill-switch", data={"csrf_token": token, "action": "release"})
    assert not asyncio.run(env.policy.kill_switch.is_engaged("asha"))


def test_global_kill_switch_bad_action(server_app: FastAPI) -> None:
    client = _admin(server_app)
    token = csrf_of(client, "/admin")
    response = client.post("/admin/kill-switch", data={"csrf_token": token, "action": "explode"})
    assert response.status_code == 400


def test_member_cannot_use_any_admin_route(server_app: FastAPI, env: Env) -> None:
    client = server_client(server_app, ASHA.tailscale_login)
    token = csrf_of(client)
    for path, data in [
        ("/admin/members", {"id": "evil", "display_name": "Evil", "role": "admin"}),
        ("/admin/members/bo/active", {}),
        ("/admin/kill-switch", {"action": "engage"}),
    ]:
        response = client.post(path, data={"csrf_token": token, **data})
        assert response.status_code == 403
    assert asyncio.run(env.members.get("evil")) is None
    assert not asyncio.run(env.policy.kill_switch.is_engaged("bo"))
