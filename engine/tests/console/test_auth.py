"""Authentication, roles, CSRF and the audit of sign-ins (TM5, TM6, SEC4, ADR-0007)."""

from __future__ import annotations

from fastapi import FastAPI

from snoozehire.console.app import SESSION_COOKIE
from tests.console.conftest import (
    ADMIN,
    ASHA,
    BO,
    LAPTOP_TOKEN,
    Env,
    csrf_of,
    laptop_client,
    server_client,
)

# --------------------------------------------------------------------------- laptop mode


def test_laptop_requires_sign_in(laptop_app: FastAPI) -> None:
    client = laptop_client(laptop_app, sign_in=False)
    response = client.get("/sheet")
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=/sheet"


def test_laptop_htmx_request_gets_hx_redirect(laptop_app: FastAPI) -> None:
    client = laptop_client(laptop_app, sign_in=False)
    response = client.get("/sheet", headers={"HX-Request": "true"})
    assert response.status_code == 401
    assert response.headers["HX-Redirect"].startswith("/login")


def test_token_link_signs_in_and_drops_token_from_url(laptop_app: FastAPI, env: Env) -> None:
    client = laptop_client(laptop_app, sign_in=False)
    response = client.get(f"/auth?token={LAPTOP_TOKEN}")
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert LAPTOP_TOKEN not in response.headers["location"]
    assert client.get("/sheet").status_code == 200
    login = [e for e in env.audit.events if e.action == "console.login"]
    assert login[-1].outcome == "ok"
    assert all(LAPTOP_TOKEN not in str(e.model_dump()) for e in env.audit.events)


def test_login_form_with_wrong_token_is_refused_and_audited(laptop_app: FastAPI, env: Env) -> None:
    client = laptop_client(laptop_app, sign_in=False)
    token = csrf_of(client, "/login")
    response = client.post("/login", data={"token": "wrong", "csrf_token": token})
    assert response.status_code == 401
    assert "not right" in response.text
    assert env.audit.events[-1].outcome == "refused"
    assert client.get("/sheet").status_code == 303


def test_login_form_with_right_token(laptop_app: FastAPI) -> None:
    client = laptop_client(laptop_app, sign_in=False)
    token = csrf_of(client, "/login?next=/controls")
    response = client.post(
        "/login", data={"token": LAPTOP_TOKEN, "csrf_token": token, "next": "/controls"}
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/controls"


def test_login_next_cannot_redirect_off_site(laptop_app: FastAPI) -> None:
    client = laptop_client(laptop_app, sign_in=False)
    token = csrf_of(client, "/login")
    for target in ("//evil.example.com/", "https://evil.example.com/", "/\\evil"):
        client.cookies.clear()
        token = csrf_of(client, "/login")
        response = client.post(
            "/login", data={"token": LAPTOP_TOKEN, "csrf_token": token, "next": target}
        )
        assert response.headers["location"] == "/"


def test_login_is_rate_limited(laptop_app: FastAPI, env: Env) -> None:
    client = laptop_client(laptop_app, sign_in=False)
    for _ in range(5):
        assert client.get("/auth?token=nope").status_code == 401
    response = client.get(f"/auth?token={LAPTOP_TOKEN}")
    assert response.status_code == 429
    assert env.audit.events[-1].outcome == "rate_limited"


def test_login_without_csrf_is_refused(laptop_app: FastAPI) -> None:
    client = laptop_client(laptop_app, sign_in=False)
    response = client.post("/login", data={"token": LAPTOP_TOKEN})
    assert response.status_code == 403


def test_session_cookie_flags_on_laptop(laptop_app: FastAPI) -> None:
    client = laptop_client(laptop_app, sign_in=False)
    response = client.get(f"/auth?token={LAPTOP_TOKEN}")
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    assert "httponly" in cookie.lower()
    assert "samesite=strict" in cookie.lower()
    assert "secure" not in cookie.lower()  # plain http on localhost


def test_logout_ends_the_session(laptop_app: FastAPI) -> None:
    client = laptop_client(laptop_app)
    token = csrf_of(client)
    response = client.post("/logout", data={"csrf_token": token})
    assert response.status_code == 303
    assert client.get("/sheet").status_code == 303


def test_laptop_member_is_admin_by_default(laptop_app: FastAPI, env: Env) -> None:
    env.members._members.pop("asha")  # pyright: ignore[reportPrivateUsage]
    client = laptop_client(laptop_app)
    assert client.get("/admin").status_code == 200


# --------------------------------------------------------------------------- server mode


def test_server_identity_header_maps_to_member(server_app: FastAPI) -> None:
    client = server_client(server_app, ASHA.tailscale_login)
    response = client.get("/sheet")
    assert response.status_code == 200
    assert "Asha Test" in response.text
    cookie = response.headers["set-cookie"].lower()
    assert "secure" in cookie and "samesite=strict" in cookie


def test_server_login_match_is_case_insensitive(server_app: FastAPI) -> None:
    client = server_client(server_app, "ASHA.Test@Example.com")
    assert client.get("/sheet").status_code == 200


def test_server_without_identity_is_401(server_app: FastAPI) -> None:
    client = server_client(server_app, None)
    response = client.get("/sheet")
    assert response.status_code == 401


def test_server_unknown_identity_is_403(server_app: FastAPI) -> None:
    client = server_client(server_app, "stranger@example.com")
    assert client.get("/sheet").status_code == 403


def test_server_inactive_member_is_403(server_app: FastAPI, env: Env) -> None:
    env.members._members["bo"] = BO.model_copy(update={"active": False})  # pyright: ignore[reportPrivateUsage]
    client = server_client(server_app, BO.tailscale_login)
    assert client.get("/sheet").status_code == 403


def test_server_identity_header_from_untrusted_peer_is_ignored(server_app: FastAPI) -> None:
    # Someone on the tailnet hitting the port directly cannot forge an identity.
    client = server_client(server_app, ADMIN.tailscale_login, peer=("100.64.0.7", 41000))
    response = client.get("/admin")
    assert response.status_code == 403
    assert "tailscale serve" in response.text


def test_server_funnel_requests_never_reach_console_routes(server_app: FastAPI) -> None:
    client = server_client(server_app, ASHA.tailscale_login)
    response = client.get("/sheet", headers={"Tailscale-Funnel-Request": "?1"})
    assert response.status_code == 403


def test_server_session_follows_identity_not_cookie(server_app: FastAPI) -> None:
    # A cookie minted for Asha must not let Bo's identity act as Asha (or vice versa).
    asha = server_client(server_app, ASHA.tailscale_login)
    asha.get("/sheet")
    asha.headers["Tailscale-User-Login"] = BO.tailscale_login or ""
    response = asha.get("/sheet")
    assert "Bo Test" in response.text
    assert "Asha Test" not in response.text


def test_server_has_no_token_sign_in(server_app: FastAPI) -> None:
    client = server_client(server_app, None)
    assert client.get(f"/auth?token={LAPTOP_TOKEN}").status_code == 404
    assert "Tailscale" in client.get("/login").text


# --------------------------------------------------------------------------- roles, CSRF


def test_member_cannot_open_admin(server_app: FastAPI) -> None:
    client = server_client(server_app, ASHA.tailscale_login)
    assert client.get("/admin").status_code == 403
    token = csrf_of(client)
    response = client.post(
        "/admin/kill-switch", data={"action": "engage", "csrf_token": token}
    )
    assert response.status_code == 403


def test_admin_can_open_admin(server_app: FastAPI) -> None:
    client = server_client(server_app, ADMIN.tailscale_login)
    assert client.get("/admin").status_code == 200


def test_post_without_csrf_is_refused(server_app: FastAPI, env: Env) -> None:
    client = server_client(server_app, ASHA.tailscale_login)
    client.get("/sheet")
    response = client.post("/controls/kill", data={"reason": "no token"})
    assert response.status_code == 403
    assert not env.policy.kill_switch._states  # pyright: ignore[reportPrivateUsage]


def test_post_with_wrong_csrf_is_refused(server_app: FastAPI) -> None:
    client = server_client(server_app, ASHA.tailscale_login)
    client.get("/sheet")
    response = client.post("/controls/kill", data={"csrf_token": "forged"})
    assert response.status_code == 403


def test_csrf_header_works_for_htmx(server_app: FastAPI, env: Env) -> None:
    client = server_client(server_app, ASHA.tailscale_login)
    token = csrf_of(client)
    response = client.post(
        "/controls/pause", data={"module": "apply"}, headers={"X-CSRF-Token": token}
    )
    assert response.status_code == 303
    assert env.policy._pauses  # pyright: ignore[reportPrivateUsage]


def test_cross_site_origin_is_refused_even_with_token(server_app: FastAPI) -> None:
    client = server_client(server_app, ASHA.tailscale_login)
    token = csrf_of(client)
    response = client.post(
        "/controls/pause",
        data={"module": "apply", "csrf_token": token},
        headers={"Origin": "https://evil.example.com"},
    )
    assert response.status_code == 403


def test_same_origin_header_is_accepted(server_app: FastAPI) -> None:
    client = server_client(server_app, ASHA.tailscale_login)
    token = csrf_of(client)
    response = client.post(
        "/controls/pause",
        data={"module": "apply", "csrf_token": token},
        headers={"Origin": "https://snoozehire.example.ts.net"},
    )
    assert response.status_code == 303


def test_csrf_token_of_one_member_does_not_work_for_another(server_app: FastAPI) -> None:
    asha = server_client(server_app, ASHA.tailscale_login)
    token = csrf_of(asha)
    bo = server_client(server_app, BO.tailscale_login)
    bo.get("/sheet")
    response = bo.post("/controls/kill", data={"csrf_token": token})
    assert response.status_code == 403
