"""``install`` and ``member add/remove`` with a fake command runner (TM1, TM2, TM6, TM9,
SEC1, ADR-0011)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
import yaml

from snoozehire.contracts.config import MemberRole, ServerConfig, SnoozeHireConfig
from snoozehire.server.images import version_tag
from snoozehire.server.keys import read_text_secret
from snoozehire.server.ops import (
    InstallOptions,
    PreflightFailed,
    ServerOpError,
    add_member,
    install,
    remove_member,
)
from snoozehire.server.state import ServerLayout
from tests.deploy.helpers import HOSTNAME, NOW, FakeRunner, fake_digest


@pytest.fixture
def layout(tmp_path: Path) -> ServerLayout:
    return ServerLayout(tmp_path / "srv")


@pytest.fixture
def runner() -> FakeRunner:
    return FakeRunner()


def _install(
    layout: ServerLayout, runner: FakeRunner, options: InstallOptions | None = None
) -> None:
    install(layout, options or InstallOptions(), runner, now=NOW)


def _add(
    layout: ServerLayout,
    runner: FakeRunner,
    member_id: str,
    *,
    login: str | None = None,
    role: MemberRole = MemberRole.MEMBER,
    start: bool = True,
) -> None:
    add_member(
        layout,
        runner,
        member_id=member_id,
        display_name=f"{member_id.title()} Test",
        role=role,
        tailscale_login=login,
        start=start,
        now=NOW,
    )


# --------------------------------------------------------------------------- preflight


def test_install_stops_when_docker_is_missing(layout: ServerLayout) -> None:
    runner = FakeRunner(installed={"tailscale"})
    with pytest.raises(PreflightFailed, match="docker is not installed") as err:
        _install(layout, runner)
    assert "Install Docker" in str(err.value)
    assert not layout.root.exists()


def test_install_stops_when_the_daemon_or_compose_fails(layout: ServerLayout) -> None:
    runner = FakeRunner()
    runner.fail("docker compose version")
    with pytest.raises(PreflightFailed, match="compose"):
        _install(layout, runner)


def test_install_needs_a_signed_in_tailscale(layout: ServerLayout) -> None:
    with pytest.raises(PreflightFailed, match="not signed in"):
        _install(layout, FakeRunner(tailscale_running=False))
    with pytest.raises(PreflightFailed, match="tailscale is not installed"):
        _install(layout, FakeRunner(installed={"docker"}))


def test_install_without_tailscale_is_allowed(layout: ServerLayout) -> None:
    runner = FakeRunner(installed={"docker"})
    _install(layout, runner, InstallOptions(require_tailscale=False))
    assert layout.load_state().hostname is None
    assert not any(call[0] == "tailscale" for call in runner.calls)


# --------------------------------------------------------------------------- install


def test_install_creates_keys_files_and_starts(layout: ServerLayout, runner: FakeRunner) -> None:
    _install(layout, runner)
    for path in (
        layout.kek_file,
        layout.backup_key_file,
        layout.compose_file,
        layout.env_file,
        layout.workers_file,
        layout.server_config_file,
        layout.state_file,
    ):
        assert path.is_file(), path
    if os.name != "nt":
        assert stat.S_IMODE(layout.kek_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(layout.secrets_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(layout.env_file.stat().st_mode) == 0o600
    state = layout.load_state()
    assert state.hostname == HOSTNAME
    assert state.images.pinned
    assert state.images.engine == fake_digest(
        f"ghcr.io/ayush-devv/snoozehire-engine:{version_tag()}"
    )
    env = layout.env_file.read_text(encoding="utf-8")
    assert f"SNOOZEHIRE_ENGINE_IMAGE={state.images.engine}" in env
    order = [
        runner.index("docker pull"),
        runner.index("image inspect"),
        runner.index("up --detach"),
    ]
    assert order == sorted(order)


def test_install_pulls_and_pins_from_the_admins_own_registry(
    layout: ServerLayout, runner: FakeRunner
) -> None:
    """Found live: images are not published yet and install only pulled from ghcr, so a
    server could not be installed at all. Images the admin built and pushed to their own
    registry are pulled and pinned by digest the same way."""
    options = InstallOptions(image_tag="dev", image_registry="localhost:5000")
    _install(layout, runner, options)
    state = layout.load_state()
    assert runner.ran("docker pull localhost:5000/snoozehire-engine:dev")
    assert runner.ran("docker pull localhost:5000/snoozehire-worker:dev")
    assert state.images.engine == fake_digest("localhost:5000/snoozehire-engine:dev")
    assert state.image_registry == "localhost:5000"


@pytest.mark.parametrize("registry", ["https://ghcr.io/x", "ghcr.io/x y", "Ghcr.io", "a/../b"])
def test_install_refuses_a_malformed_registry(layout: ServerLayout, registry: str) -> None:
    with pytest.raises(ValueError, match="invalid image registry"):
        _install(layout, FakeRunner(), InstallOptions(image_registry=registry))
    assert not layout.root.exists()


def test_install_uses_a_given_tag(layout: ServerLayout, runner: FakeRunner) -> None:
    _install(layout, runner, InstallOptions(image_tag="dev", start=False))
    state = layout.load_state()
    assert state.images.engine == "ghcr.io/ayush-devv/snoozehire-engine:dev"
    assert not runner.ran("docker pull")
    assert not runner.ran("up --detach")


def test_reinstall_keeps_keys_and_members(layout: ServerLayout, runner: FakeRunner) -> None:
    _install(layout, runner)
    _add(layout, runner, "asha")
    kek = layout.kek_file.read_bytes()
    backup_key = layout.backup_key_file.read_bytes()
    _install(layout, runner)
    assert layout.kek_file.read_bytes() == kek
    assert layout.backup_key_file.read_bytes() == backup_key
    assert [m.id for m in layout.load_state().members] == ["asha"]


def test_install_prints_tailscale_commands_or_runs_them(
    layout: ServerLayout, runner: FakeRunner
) -> None:
    report = install(layout, InstallOptions(), runner, now=NOW)
    assert any("tailscale serve" in w for w in report.warnings)
    assert any("export-keys" in w for w in report.warnings)
    assert not runner.ran("tailscale serve")
    runner2 = FakeRunner()
    install(
        ServerLayout(layout.root.parent / "srv2"),
        InstallOptions(configure_tailscale=True, webhook_funnel=True),
        runner2,
        now=NOW,
    )
    serve = runner2.calls[runner2.index("tailscale serve")]
    funnel = runner2.calls[runner2.index("tailscale funnel")]
    assert "--https=443" in serve
    assert "--https=8443" in funnel
    assert "--set-path=/webhooks/whatsapp" in funnel
    # Funnel reaches the webhook's own app, never the console's port (ADR-0008).
    assert funnel[-1] == "http://127.0.0.1:8767/webhooks/whatsapp"


def test_install_reports_a_failing_tailscale_serve(layout: ServerLayout) -> None:
    runner = FakeRunner()
    runner.fail("tailscale serve")
    with pytest.raises(Exception, match="serve"):
        _install(layout, runner, InstallOptions(configure_tailscale=True))


# --------------------------------------------------------------------------- members


def test_add_member(layout: ServerLayout, runner: FakeRunner) -> None:
    _install(layout, runner)
    _add(layout, runner, "asha", login="asha.test@example.com")
    state = layout.load_state()
    assert state.member("asha") is not None
    token = read_text_secret(layout.supervisor_token_file("asha"))
    vnc = read_text_secret(layout.vnc_password_file("asha"))
    assert len(token) >= 40
    assert len(vnc) == 8
    if os.name != "nt":
        assert stat.S_IMODE(layout.supervisor_token_file("asha").stat().st_mode) == 0o600
    compose = yaml.safe_load(layout.compose_file.read_text(encoding="utf-8"))
    assert "worker-asha" in compose["services"]
    up = runner.calls[-1]
    assert up[-2:] == ("engine", "worker-asha")
    config = SnoozeHireConfig.model_validate(
        yaml.safe_load(layout.member_config_file("asha").read_text(encoding="utf-8"))
    )
    assert config.member_id == "asha"
    server = ServerConfig.model_validate(
        yaml.safe_load(layout.server_config_file.read_text(encoding="utf-8"))
    )
    assert server.members[0].tailscale_login == "asha.test@example.com"
    assert layout.worker_home("asha").is_dir()
    assert layout.member_runs_dir("asha").is_dir()


def test_secrets_never_land_in_generated_files(layout: ServerLayout, runner: FakeRunner) -> None:
    _install(layout, runner)
    _add(layout, runner, "asha")
    _add(layout, runner, "ops", role=MemberRole.ADMIN)
    secrets = [read_text_secret(layout.supervisor_token_file(m)) for m in ("asha", "ops")] + [
        read_text_secret(layout.vnc_password_file(m)) for m in ("asha", "ops")
    ]
    kek = layout.kek_file.read_text(encoding="utf-8").strip()
    for path in (
        layout.compose_file,
        layout.env_file,
        layout.workers_file,
        layout.state_file,
        layout.server_config_file,
    ):
        text = path.read_text(encoding="utf-8")
        for secret in [*secrets, kek]:
            assert secret not in text, path.name
    for env in runner.envs:
        for secret in secrets:
            assert env is None or secret not in "".join(env.values())


def test_add_member_rejects_bad_input(layout: ServerLayout, runner: FakeRunner) -> None:
    _install(layout, runner)
    with pytest.raises(ValueError, match="invalid member id"):
        _add(layout, runner, "Bad_Id")
    _add(layout, runner, "asha", login="asha.test@example.com")
    with pytest.raises(ServerOpError, match="already exists"):
        _add(layout, runner, "asha")
    with pytest.raises(ServerOpError, match="Tailscale login"):
        _add(layout, runner, "asha-2", login="asha.test@example.com")


def test_member_indexes_are_never_reused(layout: ServerLayout, runner: FakeRunner) -> None:
    _install(layout, runner)
    _add(layout, runner, "asha")
    _add(layout, runner, "bo")
    remove_member(layout, runner, member_id="asha", now=NOW)
    _add(layout, runner, "cy")
    indexes = {m.id: m.index for m in layout.load_state().members}
    assert indexes == {"bo": 2, "cy": 3}


def test_add_member_without_start(layout: ServerLayout, runner: FakeRunner) -> None:
    _install(layout, runner)
    calls = len(runner.calls)
    _add(layout, runner, "asha", start=False)
    assert len(runner.calls) == calls


def test_remove_member_keeps_data_but_revokes_token(
    layout: ServerLayout, runner: FakeRunner
) -> None:
    _install(layout, runner)
    _add(layout, runner, "asha")
    (layout.worker_home("asha") / "profile.marker").write_text("x", encoding="utf-8")
    report = remove_member(layout, runner, member_id="asha", now=NOW)
    assert not layout.supervisor_token_file("asha").exists()
    assert not layout.vnc_password_file("asha").exists()
    assert (layout.worker_home("asha") / "profile.marker").exists()
    assert layout.member_config_file("asha").exists()
    assert runner.ran("rm --stop --force worker-asha")
    assert not runner.ran("store delete")
    assert "worker-asha" not in layout.compose_file.read_text(encoding="utf-8")
    assert any("--purge" in w for w in report.warnings)


def test_remove_member_purge_deletes_everything(layout: ServerLayout, runner: FakeRunner) -> None:
    _install(layout, runner)
    _add(layout, runner, "asha")
    remove_member(layout, runner, member_id="asha", purge=True, now=NOW)
    assert not layout.worker_home("asha").exists()
    assert not layout.member_runs_dir("asha").exists()
    assert not layout.member_config_file("asha").parent.exists()
    delete = runner.calls[runner.index("store delete")]
    assert delete[delete.index("--member") : delete.index("--member") + 2] == ("--member", "asha")
    assert "--yes" in delete


def test_remove_unknown_member(layout: ServerLayout, runner: FakeRunner) -> None:
    _install(layout, runner)
    with pytest.raises(ServerOpError, match="no member"):
        remove_member(layout, runner, member_id="ghost", now=NOW)


def test_compose_failure_surfaces(layout: ServerLayout, runner: FakeRunner) -> None:
    _install(layout, runner)
    runner.fail("worker-asha")
    with pytest.raises(Exception, match="compose up"):
        _add(layout, runner, "asha")
