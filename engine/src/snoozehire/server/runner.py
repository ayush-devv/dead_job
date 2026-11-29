"""Run external commands (``docker``, ``tailscale``) behind a small interface.

The server CLI never shells out directly: everything goes through a
:class:`CommandRunner`, so tests substitute a fake and never touch a real Docker
daemon, Tailscale or the network (BUILD_BRIEF rule 2). Commands are argv lists and are
never run through a shell.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from snoozehire.contracts.errors import SnoozeHireError

__all__ = ["CommandFailed", "CommandResult", "CommandRunner", "SubprocessRunner"]


@dataclass(frozen=True, slots=True)
class CommandResult:
    """What one finished command produced."""

    argv: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        """True when the command exited with status 0."""
        return self.returncode == 0


class CommandFailed(SnoozeHireError):
    """A required external command failed; ``result`` holds its output."""

    code = "command_failed"

    def __init__(self, result: CommandResult, what: str = "") -> None:
        tail = (result.stderr or result.stdout).strip().splitlines()[-3:]
        detail = " | ".join(tail)
        label = what or " ".join(result.argv[:3])
        super().__init__(f"{label} failed (exit {result.returncode}): {detail}".rstrip(": "))
        self.result = result


@runtime_checkable
class CommandRunner(Protocol):
    """Runs one command to completion. Implementations never use a shell."""

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """Run ``argv`` and return its result (a non-zero exit is not an exception)."""
        ...

    def which(self, name: str) -> str | None:
        """Return the path of executable ``name`` or None when it is not installed."""
        ...


class SubprocessRunner:
    """The real runner: :func:`subprocess.run` without a shell."""

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """Run ``argv``; a timeout or a missing executable becomes a failed result."""
        args = tuple(argv)
        try:
            done = subprocess.run(  # noqa: S603 - argv list, never a shell
                list(args),
                cwd=cwd,
                env=dict(env) if env is not None else None,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except FileNotFoundError:
            return CommandResult(args, 127, "", f"{args[0]}: command not found")
        except subprocess.TimeoutExpired:
            return CommandResult(args, 124, "", f"{args[0]}: timed out after {timeout_s}s")
        return CommandResult(args, done.returncode, done.stdout or "", done.stderr or "")

    def which(self, name: str) -> str | None:
        """Look ``name`` up on ``PATH``."""
        return shutil.which(name)
