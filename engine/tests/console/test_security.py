"""Security headers, host pinning, settings validation, secrets files, rate limiting (SEC4)."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from snoozehire.console.audit import scrub
from snoozehire.console.ratelimit import SlidingWindowLimiter
from snoozehire.console.settings import ConsoleSettings, load_or_create_secret
from snoozehire.console.web import deep_merge, safe_next, split_list
from snoozehire.contracts.config import RunMode
from tests.console.conftest import LAPTOP_TOKEN, LOCAL_PEER, SESSION_SECRET, laptop_client


def test_security_headers_on_pages(laptop: TestClient) -> None:
    response = laptop.get("/sheet")
    headers = response.headers
    csp = headers["content-security-policy"]
    assert "default-src 'self'" in csp
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "frame-src 'none'" in csp
    assert headers["x-frame-options"] == "DENY"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "same-origin"  # see test_browser_forms.py
    assert headers["cache-control"] == "no-store"
    assert "strict-transport-security" not in headers


def test_hsts_in_server_mode(server_app: FastAPI) -> None:
    client = TestClient(server_app, base_url="https://snoozehire.example.ts.net", client=LOCAL_PEER)
    assert "max-age" in client.get("/healthz").headers["strict-transport-security"]


def test_static_css_is_served_and_cacheable(laptop: TestClient) -> None:
    response = laptop.get("/static/app.css")
    assert response.status_code == 200
    assert (
        "cache-control" not in response.headers or response.headers["cache-control"] != "no-store"
    )


def test_healthz_reveals_nothing(laptop_app: FastAPI) -> None:
    client = laptop_client(laptop_app, sign_in=False)
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_laptop_rejects_foreign_host_header(laptop_app: FastAPI) -> None:
    # DNS rebinding: a page on evil.example.com resolving to 127.0.0.1.
    client = TestClient(laptop_app, base_url="http://evil.example.com:8765", client=LOCAL_PEER)
    assert client.get("/healthz").status_code == 400
    assert client.get(f"/auth?token={LAPTOP_TOKEN}").status_code == 400


def test_404_renders_page(laptop: TestClient) -> None:
    response = laptop.get("/nope")
    assert response.status_code == 404
    assert "Not found" in response.text
    htmx = laptop.get("/nope", headers={"HX-Request": "true"})
    assert htmx.status_code == 404
    assert "<html" not in htmx.text


def test_no_docs_or_openapi(laptop: TestClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert laptop.get(path).status_code == 404


def test_body_carries_csrf_for_htmx(laptop: TestClient) -> None:
    page = laptop.get("/sheet").text
    assert 'hx-headers=\'{"X-CSRF-Token": "' in page


# --------------------------------------------------------------------------- settings model


def test_laptop_mode_needs_a_long_token() -> None:
    with pytest.raises(ValidationError):
        ConsoleSettings(session_secret=SecretStr(SESSION_SECRET))
    with pytest.raises(ValidationError):
        ConsoleSettings(session_secret=SecretStr(SESSION_SECRET), laptop_token=SecretStr("short"))


def test_session_secret_must_be_long() -> None:
    with pytest.raises(ValidationError):
        ConsoleSettings(mode=RunMode.SERVER, session_secret=SecretStr("too-short"))


def test_novnc_template_must_be_https() -> None:
    with pytest.raises(ValidationError):
        ConsoleSettings(
            mode=RunMode.SERVER,
            session_secret=SecretStr(SESSION_SECRET),
            novnc_url_template="http://worker.example.com/vnc.html",
        )
    local = ConsoleSettings(
        mode=RunMode.SERVER,
        session_secret=SecretStr(SESSION_SECRET),
        novnc_url_template="http://127.0.0.1:6080/vnc.html?m={member_id}",
    )
    assert local.novnc_url("asha") == "http://127.0.0.1:6080/vnc.html?m=asha"
    assert local.frame_origin() == "http://127.0.0.1:6080"


def test_mode_defaults() -> None:
    laptop = ConsoleSettings(
        session_secret=SecretStr(SESSION_SECRET), laptop_token=SecretStr(LAPTOP_TOKEN)
    )
    assert laptop.hosts == ("127.0.0.1", "localhost")
    assert not laptop.cookies_secure
    assert laptop.novnc_url("asha") is None
    assert laptop.frame_origin() is None
    server = ConsoleSettings(mode=RunMode.SERVER, session_secret=SecretStr(SESSION_SECRET))
    assert server.hosts == ("*",)
    assert server.cookies_secure
    assert SESSION_SECRET not in repr(server)
    assert LAPTOP_TOKEN not in repr(laptop)


def test_load_or_create_secret_is_private_and_stable(tmp_path: Path) -> None:
    path = tmp_path / "console" / "token"
    first = load_or_create_secret(path)
    second = load_or_create_secret(path)
    assert first.get_secret_value() == second.get_secret_value()
    assert len(first.get_secret_value()) >= 40
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    path.write_text("", encoding="utf-8")
    assert load_or_create_secret(path).get_secret_value() != first.get_secret_value()


# --------------------------------------------------------------------------- helpers


def test_rate_limiter_window_and_reset() -> None:
    now = [0.0]
    limiter = SlidingWindowLimiter(2, 10, clock=lambda: now[0], max_keys=3)
    assert limiter.allow("a")
    assert limiter.allow("a")
    assert not limiter.allow("a")
    now[0] = 10.5
    assert limiter.allow("a")
    limiter.reset("a")
    assert limiter.allow("a")
    assert limiter.allow("a")
    for key in ("b", "c", "d", "e"):
        assert limiter.allow(key)
    with pytest.raises(ValueError, match="max_events"):
        SlidingWindowLimiter(0, 1)


def test_scrub_drops_credential_keys() -> None:
    assert scrub({"token": "x", "app_password": "y", "Secret": "z", "rows": 3}) == {"rows": 3}


def test_safe_next() -> None:
    assert safe_next("/controls") == "/controls"
    for bad in (None, "", "https://evil.example.com", "//evil.example.com", "/\\evil", "sheet"):
        assert safe_next(bad) == "/"


def test_split_list_dedupes_case_insensitively() -> None:
    assert split_list("Pune, pune,\nHyderabad, ,") == ["Pune", "Hyderabad"]


def test_deep_merge_merges_nested_dicts() -> None:
    merged = deep_merge({"a": {"b": 1, "c": 2}, "d": [1]}, {"a": {"c": 3}, "d": [2]})
    assert merged == {"a": {"b": 1, "c": 3}, "d": [2]}
