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

from snoozehire.contracts.connectors import SecretStore
from snoozehire.contracts.driver import BrainDriver, FakeDriver, ScriptItem
from snoozehire.mcp.access import ToolAccess

from .claude_code import ClaudeCodeDriver, ClaudeCodeSettings, ProcessRunner

__all__ = ["DRIVER_ENV", "DriverKind", "create_driver", "driver_kind_from_env"]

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
