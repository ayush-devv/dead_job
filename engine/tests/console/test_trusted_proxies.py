"""The server console trusts the proxy the installer configured (TM5, ADR-0007 control 6).

Found live on a fresh team server: compose passed SNOOZEHIRE_CONSOLE_TRUSTED_PROXIES but
the console never read it, so it trusted only 127.0.0.1 and refused every member with
403 ("only reachable through tailscale serve")."""

from __future__ import annotations

from pathlib import Path

import pytest

from snoozehire.console.app import create_app
from snoozehire.console.wiring import TRUSTED_PROXIES_ENV, make_settings
from snoozehire.contracts.config import RunMode
from tests.console.conftest import ASHA, Env, server_client

GATEWAY = ("10.89.0.1", 50000)


def test_a_member_arriving_from_the_configured_gateway_is_signed_in(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TRUSTED_PROXIES_ENV, "10.89.0.1")
    settings = make_settings(tmp_path, mode=RunMode.SERVER)
    app = create_app(env.deps, settings)
    assert server_client(app, ASHA.tailscale_login, peer=GATEWAY).get("/sheet").status_code == 200
    # Anyone else who reaches the port directly still cannot claim an identity.
    other = server_client(app, ASHA.tailscale_login, peer=("10.89.0.7", 50000))
    assert other.get("/sheet").status_code == 403


def test_a_list_is_accepted_and_a_bad_entry_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TRUSTED_PROXIES_ENV, " 10.89.0.1 , ::1 ")
    assert make_settings(tmp_path, mode=RunMode.SERVER).trusted_proxies == ("10.89.0.1", "::1")
    monkeypatch.setenv(TRUSTED_PROXIES_ENV, "10.89.0.1,tailscale")
    with pytest.raises(ValueError, match="'tailscale' is not an IP address"):
        make_settings(tmp_path, mode=RunMode.SERVER)


def test_unset_keeps_loopback_and_the_laptop_ignores_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(TRUSTED_PROXIES_ENV, raising=False)
    assert make_settings(tmp_path, mode=RunMode.SERVER).trusted_proxies == ("127.0.0.1", "::1")
    monkeypatch.setenv(TRUSTED_PROXIES_ENV, "10.89.0.1")
    assert make_settings(tmp_path).trusted_proxies == ("127.0.0.1", "::1")
