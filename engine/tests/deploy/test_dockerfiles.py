"""Static checks of the images and units (ADR-0005, ADR-0007, ADR-0011, SEC3, H10).

Building the images needs Docker and the network, so CI does that (live-only here);
these tests pin the properties the threat model relies on.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from tests.deploy.helpers import REPO_ROOT

WORKER = REPO_ROOT / "worker"
DEPLOY = REPO_ROOT / "deploy"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_worker_image_pins_claude_code_and_runs_unprivileged() -> None:
    text = _text(WORKER / "Dockerfile")
    assert re.search(r"^ARG CLAUDE_CODE_VERSION$", text, re.MULTILINE), "no default version"
    assert '@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}"' in text
    # Found live: linking cli.js (gone in current versions) broke npm's working link.
    assert "cli.js" not in text
    assert "&& claude --version" in text
    assert "exit 1" in text  # an empty version fails the build
    assert "COPY engine/src/snoozehire/server/supervisor.py /opt/snoozehire/supervisor.py" in text
    assert re.search(r"^USER 10001$", text, re.MULTILINE)
    assert "DISABLE_AUTOUPDATER=1" in text
    assert "docker.sock" not in text


def test_engine_image_installs_the_lock_exactly_and_runs_unprivileged() -> None:
    text = _text(DEPLOY / "engine.Dockerfile")
    assert "uv export --frozen" in text
    assert "--no-deps" in text  # the wheel never pulls unpinned dependencies
    # Found live: bookworm's SQLite 3.40 is too old for DBOS on Python 3.12 (needs 3.42).
    assert "ARG BASE_IMAGE=python:3.12-slim-trixie" in text
    assert re.search(r"^USER 10001$", text, re.MULTILINE)
    assert "COPY skills/ /opt/snoozehire/skills/" in text
    # Found live: the wheel build needs ../skills too (engine/hatch_build.py), so the
    # build stage copies it before `uv build`.
    assert text.index("COPY skills/ skills/") < text.index("uv build --wheel")
    assert "SNOOZEHIRE_SKILLS_DIR=/opt/snoozehire/skills" in text
    assert "docker.sock" not in text
    # The console, the engine tools and the WhatsApp webhook app each have their own port.
    exposed = [p for line in re.findall(r"^EXPOSE (.+)$", text, re.MULTILINE) for p in line.split()]
    assert exposed == ["8765", "8766", "8767"]


def test_deploy_readme_sends_funnel_to_the_webhook_port_only() -> None:
    """ADR-0008: Funnel's target is the webhook app's port, never the console's."""
    text = _text(DEPLOY / "README.md")
    [funnel] = [line for line in text.splitlines() if "tailscale funnel" in line]
    assert "127.0.0.1:8767" in funnel
    assert "8765" not in funnel


def _entrypoint_commands() -> list[str]:
    text = _text(WORKER / "entrypoint.sh")
    joined = re.sub(r"\\\n\s*", " ", text)
    return [
        line.strip()
        for line in joined.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_entrypoint_binds_outside_listeners_to_the_member_address_only() -> None:
    lines = _entrypoint_commands()
    assert lines[0] == "set -euo pipefail"
    chromium = next(line for line in lines if line.startswith("chromium "))
    args = shlex.split(chromium.rstrip("&"))
    assert "--remote-debugging-address=127.0.0.1" in args
    socat = next(line for line in lines if line.startswith("socat "))
    assert "bind=${SNOOZEHIRE_BIND_IP}" in socat
    assert "TCP:127.0.0.1:" in socat
    vnc = next(line for line in lines if line.startswith("x11vnc "))
    assert "-localhost" in vnc
    assert "-passwdfile" in vnc
    websockify = next(line for line in lines if line.startswith("websockify "))
    assert '"${SNOOZEHIRE_BIND_IP}:${NOVNC_PORT}" 127.0.0.1:5900' in websockify
    assert "python3 /opt/snoozehire/supervisor.py &" in lines
    assert "wait -n" in lines


def test_entrypoint_clears_a_stale_display_lock_before_xvfb() -> None:
    """Found live: /tmp survives a container stop and start, and Xvfb refused to start
    while its old lock existed, so the worker restarted forever after an update."""
    lines = _entrypoint_commands()
    clear = next(i for i, line in enumerate(lines) if '"/tmp/.X${DISPLAY_NUM#:}-lock"' in line)
    xvfb = next(i for i, line in enumerate(lines) if line.startswith("Xvfb "))
    assert lines[clear].startswith("rm -f ")
    assert clear < xvfb


def test_entrypoint_does_not_evade_detection() -> None:
    """No fingerprint, user-agent or automation-flag changes (requirements section 5.3)."""
    text = _text(WORKER / "entrypoint.sh").lower()
    for flag in ("--user-agent", "automationcontrolled", "--disable-blink-features", "stealth"):
        assert flag not in text, flag


def test_nightly_backup_unit_runs_an_online_backup() -> None:
    service = _text(DEPLOY / "systemd" / "snoozehire-backup.service")
    exec_line = next(line for line in service.splitlines() if line.startswith("ExecStart="))
    argv = exec_line.removeprefix("ExecStart=").split()
    assert argv[1:4] == ["server", "backup", "--online"]
    assert "--keep" in argv
    timer = _text(DEPLOY / "systemd" / "snoozehire-backup.timer")
    assert "Persistent=true" in timer
    assert "OnCalendar=" in timer
