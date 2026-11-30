"""Pre-install checks and Tailscale setup commands (TM1, SEC4, ADR-0002, ADR-0008).

``install`` checks that Docker with the compose plugin is available and that Tailscale
is installed and signed in, because the console is only ever served over the tailnet.

Tailscale Funnel is enabled **per HTTPS port**, so the console and the public WhatsApp
webhook use different ports: the console on 443 (tailnet only, ``tailscale serve``),
the webhook on 8443 with only the ``/webhooks/whatsapp`` path (``tailscale funnel``).
The exact flag spellings are verified live in spike S5.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import cast

from .runner import CommandRunner
from .state import ServerState

__all__ = [
    "WEBHOOK_PATH",
    "CheckResult",
    "check_compose",
    "check_docker",
    "check_tailscale",
    "funnel_command",
    "run_preflight",
    "serve_command",
    "tailscale_hostname",
]

WEBHOOK_PATH = "/webhooks/whatsapp"


@dataclass(frozen=True, slots=True)
class CheckResult:
    """One pre-install check."""

    name: str
    ok: bool
    detail: str = ""
    hint: str = ""


def check_docker(runner: CommandRunner) -> CheckResult:
    """Docker is installed and the daemon answers."""
    if runner.which("docker") is None:
        return CheckResult(
            "docker", False, "docker is not installed", "Install Docker Engine (docs.docker.com)."
        )
    result = runner.run(["docker", "version", "--format", "{{.Server.Version}}"], timeout_s=30)
    if not result.ok:
        return CheckResult(
            "docker",
            False,
            "the Docker daemon is not reachable",
            "Start Docker and add your user to the 'docker' group, then log in again.",
        )
    return CheckResult("docker", True, f"Docker {result.stdout.strip()}")


def check_compose(runner: CommandRunner) -> CheckResult:
    """The ``docker compose`` v2 plugin is available."""
    result = runner.run(["docker", "compose", "version", "--short"], timeout_s=30)
    if not result.ok:
        return CheckResult(
            "compose",
            False,
            "docker compose is not available",
            "Install the Docker Compose v2 plugin (package docker-compose-plugin).",
        )
    return CheckResult("compose", True, f"Compose {result.stdout.strip()}")


def _status(runner: CommandRunner) -> dict[str, object] | None:
    result = runner.run(["tailscale", "status", "--json"], timeout_s=30)
    if not result.ok:
        return None
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return cast("dict[str, object]", data) if isinstance(data, dict) else None


def tailscale_hostname(runner: CommandRunner) -> str | None:
    """This machine's tailnet DNS name (without the trailing dot), or None."""
    status = _status(runner)
    if status is None:
        return None
    me = status.get("Self")
    if not isinstance(me, dict):
        return None
    name = cast("dict[str, object]", me).get("DNSName")
    if not isinstance(name, str) or not name.strip("."):
        return None
    return name.rstrip(".")


def check_tailscale(runner: CommandRunner) -> CheckResult:
    """Tailscale is installed and this machine is signed in to a tailnet."""
    if runner.which("tailscale") is None:
        return CheckResult(
            "tailscale",
            False,
            "tailscale is not installed",
            "Install Tailscale (tailscale.com/download) and run: sudo tailscale up",
        )
    status = _status(runner)
    if status is None or status.get("BackendState") != "Running":
        return CheckResult(
            "tailscale",
            False,
            "Tailscale is not signed in",
            "Run: sudo tailscale up (the console is only reachable over the tailnet).",
        )
    return CheckResult("tailscale", True, f"tailnet name {tailscale_hostname(runner) or '?'}")


def run_preflight(runner: CommandRunner, *, tailscale: bool = True) -> list[CheckResult]:
    """Every check ``install`` needs."""
    checks = [check_docker(runner), check_compose(runner)]
    if tailscale:
        checks.append(check_tailscale(runner))
    return checks


def serve_command(state: ServerState) -> list[str]:
    """``tailscale serve``: the console over HTTPS, tailnet members only."""
    return [
        "tailscale",
        "serve",
        "--bg",
        f"--https={state.ports.console_https}",
        f"http://127.0.0.1:{state.ports.console_host}",
    ]


def funnel_command(state: ServerState) -> list[str]:
    """``tailscale funnel``: only the WhatsApp webhook path, on its own port."""
    return [
        "tailscale",
        "funnel",
        "--bg",
        f"--https={state.ports.webhook_https}",
        f"--set-path={WEBHOOK_PATH}",
        # The webhook's own app and port, never the console's (ADR-0008).
        f"http://127.0.0.1:{state.ports.webhook_host}{WEBHOOK_PATH}",
    ]
