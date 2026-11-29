"""Choose the brain driver for a process (ADR-0001: the engine does not care what
drives it).

``fake`` is the scripted :class:`~snoozehire.contracts.driver.FakeDriver`, used by
every test and by dry demos; it never calls a model (BUILD_BRIEF rule 2).
``claude_code`` is the real headless Claude Code driver; it needs the member's token in
the vault and is exercised against a real model only in ``pytest -m live``.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from enum import StrEnum
from pathlib import Path

from pydantic import SecretStr

from snoozehire.contracts.connectors import SecretRef, SecretStore
from snoozehire.contracts.driver import BrainDriver, FakeDriver, ScriptItem
from snoozehire.contracts.errors import SecretUnavailable
from snoozehire.mcp.access import ToolAccess

from .claude_code import ClaudeCodeDriver, ClaudeCodeSettings, ProcessRunner

__all__ = [
    "DRIVER_ENV",
    "LIVE_TOKEN_ENV",
    "DriverKind",
    "create_driver",
    "driver_kind_from_env",
    "live_driver_for_tests",
]

LIVE_TOKEN_ENV = "SNOOZEHIRE_LIVE_CLAUDE_TOKEN"  # noqa: S105 - an env var name, not a secret
"""Environment variable holding a member ``claude setup-token`` for ``pytest -m live``."""

DRIVER_ENV = "SNOOZEHIRE_DRIVER"
"""Environment variable selecting the driver: ``claude_code`` (default) or ``fake``."""


class DriverKind(StrEnum):
    """The available brain drivers."""

    FAKE = "fake"
    CLAUDE_CODE = "claude_code"


def driver_kind_from_env(default: DriverKind = DriverKind.CLAUDE_CODE) -> DriverKind:
    """Read :data:`DRIVER_ENV`; an unknown value is an error, never a silent default."""
    raw = os.environ.get(DRIVER_ENV, "").strip().lower()
    if not raw:
        return default
    try:
        return DriverKind(raw)
    except ValueError:
        msg = f"{DRIVER_ENV}={raw!r} is not one of {[k.value for k in DriverKind]}"
        raise ValueError(msg) from None


def create_driver(
    kind: DriverKind,
    *,
    settings: ClaudeCodeSettings | None = None,
    secrets: SecretStore | None = None,
    tool_access: ToolAccess | None = None,
    runner: ProcessRunner | None = None,
    script: Iterable[ScriptItem] = (),
) -> BrainDriver:
    """Build a driver. ``claude_code`` needs ``settings`` and ``secrets``."""
    if kind is DriverKind.FAKE:
        return FakeDriver(script)
    if settings is None or secrets is None:
        msg = "the claude_code driver needs settings and a secret store"
        raise ValueError(msg)
    return ClaudeCodeDriver(settings, secrets, tool_access=tool_access, runner=runner)


class _EnvTokenStore:
    """A read-only :class:`SecretStore` serving only ``claude/token`` from the
    environment, for live tests (the token never touches the vault or a log)."""

    def __init__(self, token: str) -> None:
        self._token = SecretStr(token)

    async def get(self, ref: SecretRef) -> SecretStr:
        if ref.name != "claude/token":
            msg = f"{ref.uri} is not available in live tests"
            raise SecretUnavailable(msg)
        return self._token

    async def put(self, ref: SecretRef, value: SecretStr) -> None:
        del ref, value
        msg = "the live-test secret store is read-only"
        raise SecretUnavailable(msg)

    async def delete(self, ref: SecretRef) -> None:
        del ref

    async def exists(self, ref: SecretRef) -> bool:
        return ref.name == "claude/token"


def live_driver_for_tests(tmp_path: Path, *, tool_access: ToolAccess | None = None) -> BrainDriver:
    """A real :class:`ClaudeCodeDriver` for ``pytest -m live`` checks (S2, QA4).

    Reads the token from :data:`LIVE_TOKEN_ENV`; raises :class:`LookupError` when it is
    unset, so callers can skip. Never used outside live tests.
    """
    token = os.environ.get(LIVE_TOKEN_ENV, "").strip()
    if not token:
        msg = f"set {LIVE_TOKEN_ENV} to run live driver tests"
        raise LookupError(msg)
    settings = ClaudeCodeSettings(runs_root=tmp_path / "runs")
    return ClaudeCodeDriver(settings, _EnvTokenStore(token), tool_access=tool_access)
