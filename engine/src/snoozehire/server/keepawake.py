"""Keep a laptop awake during the run window (H10, K4, IN2).

* **macOS:** ``caffeinate -i -m -s -w <pid>`` (no idle, disk or system sleep while
  SnoozeHire runs; it also stops by itself if SnoozeHire dies).
* **Linux:** ``systemd-inhibit --what=idle:sleep --mode=block sleep infinity``.
* **Windows:** ``SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)``,
  cleared again with ``ES_CONTINUOUS`` on release.

The display may still turn off; only system sleep is prevented. Nothing here evades
anything: it is the platform's own, documented power API. Process launching and the
Windows call are injectable, so tests never start ``caffeinate`` or touch the OS.

The long-running engine (``snoozehire.app.runtime.EngineRuntime``, laptop mode) calls
:meth:`KeepAwakeController.update_any` every minute with the active members' run
windows, so the machine stays awake only while a window is open.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from snoozehire.contracts.config import RunWindow

__all__ = [
    "ES_CONTINUOUS",
    "ES_SYSTEM_REQUIRED",
    "KeepAwake",
    "KeepAwakeController",
    "ProcessHandle",
    "ProcessLauncher",
    "acquire",
    "keep_awake",
    "keep_awake_command",
]

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


class ProcessHandle(Protocol):
    """The parts of :class:`subprocess.Popen` keep-awake uses."""

    def poll(self) -> int | None:
        """None while running."""
        ...

    def terminate(self) -> None:
        """Ask it to stop."""
        ...

    def wait(self, timeout: float | None = None) -> int:
        """Wait for it to exit."""
        ...


type ProcessLauncher = Callable[[Sequence[str]], ProcessHandle]
type ExecutionStateSetter = Callable[[int], int]


def _launch(argv: Sequence[str]) -> ProcessHandle:
    return subprocess.Popen(  # noqa: S603 - fixed argv, never a shell
        list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )


def _windows_setter() -> ExecutionStateSetter:
    if sys.platform != "win32":
        msg = "SetThreadExecutionState exists only on Windows"
        raise OSError(msg)
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    func = kernel32.SetThreadExecutionState
    func.restype = ctypes.c_uint32
    func.argtypes = [ctypes.c_uint32]

    def setter(flags: int) -> int:
        return int(func(flags))

    return setter


def keep_awake_command(platform: str, *, pid: int, reason: str) -> list[str] | None:
    """The helper command for ``platform`` (``darwin``/``linux``), None for others."""
    if platform == "darwin":
        return ["caffeinate", "-i", "-m", "-s", "-w", str(pid)]
    if platform.startswith("linux"):
        return [
            "systemd-inhibit",
            "--what=idle:sleep",
            "--who=SnoozeHire",
            f"--why={reason[:120]}",
            "--mode=block",
            "sleep",
            "infinity",
        ]
    return None


@dataclass
class KeepAwake:
    """An active (or failed) keep-awake hold. ``method`` says how it is held."""

    method: str
    active: bool
    detail: str = ""
    _process: ProcessHandle | None = None
    _setter: ExecutionStateSetter | None = None

    def release(self) -> None:
        """Let the machine sleep again (idempotent)."""
        if not self.active:
            return
        if self._process is not None and self._process.poll() is None:
            self._process.terminate()
            with suppress(subprocess.TimeoutExpired):
                self._process.wait(timeout=5)
        if self._setter is not None:
            self._setter(ES_CONTINUOUS)
        self.active = False


def acquire(
    reason: str,
    *,
    platform: str | None = None,
    launcher: ProcessLauncher | None = None,
    which: Callable[[str], str | None] = shutil.which,
    setter: ExecutionStateSetter | None = None,
) -> KeepAwake:
    """Start holding the machine awake; never raises (a failure is reported instead)."""
    plat = platform or sys.platform
    if plat == "win32":
        try:
            set_state = setter or _windows_setter()
        except (OSError, AttributeError) as exc:
            return KeepAwake("SetThreadExecutionState", False, f"unavailable: {exc}")
        if set_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED) == 0:
            return KeepAwake("SetThreadExecutionState", False, "the call failed")
        return KeepAwake("SetThreadExecutionState", True, _setter=set_state)
    argv = keep_awake_command(plat, pid=os.getpid(), reason=reason)
    if argv is None:
        return KeepAwake("none", False, f"no keep-awake helper for {plat}")
    if which(argv[0]) is None:
        return KeepAwake(argv[0], False, f"{argv[0]} is not installed")
    try:
        process = (launcher or _launch)(argv)
    except OSError as exc:
        return KeepAwake(argv[0], False, f"could not start {argv[0]}: {exc}")
    return KeepAwake(argv[0], True, _process=process)


@contextmanager
def keep_awake(
    reason: str,
    *,
    platform: str | None = None,
    launcher: ProcessLauncher | None = None,
    which: Callable[[str], str | None] = shutil.which,
    setter: ExecutionStateSetter | None = None,
) -> Generator[KeepAwake]:
    """Hold the machine awake inside the ``with`` block."""
    hold = acquire(reason, platform=platform, launcher=launcher, which=which, setter=setter)
    try:
        yield hold
    finally:
        hold.release()


def _default_acquire(reason: str) -> KeepAwake:
    return acquire(reason)


class KeepAwakeController:
    """Holds the machine awake exactly while the member's run window is open (H10)."""

    def __init__(self, acquirer: Callable[[str], KeepAwake] | None = None) -> None:
        self._acquire: Callable[[str], KeepAwake] = acquirer or _default_acquire
        self._hold: KeepAwake | None = None
        self._lock = threading.Lock()
        self._closed = False

    @property
    def holding(self) -> bool:
        """True while a keep-awake hold is active."""
        return self._hold is not None and self._hold.active

    def update(self, window: RunWindow | None, now: datetime) -> bool:
        """Acquire or release for ``now``; returns whether the machine is held awake.

        No window, or a window with ``keep_awake: false``, never holds the machine.
        """
        return self.update_any([window], now)

    def update_any(self, windows: Iterable[RunWindow | None], now: datetime) -> bool:
        """Like :meth:`update` for several members on one machine: hold it awake while
        **any** of their windows with ``keep_awake`` is open (H10, TM7). Thread-safe;
        after :meth:`close` it never acquires again."""
        want = any(w is not None and w.keep_awake and w.contains(now) for w in windows)
        with self._lock:
            if want and not self._closed and not self.holding:
                self._hold = self._acquire("SnoozeHire run window")
            elif not want and self._hold is not None:
                self._hold.release()
                self._hold = None
            return self.holding

    def close(self) -> None:
        """Release any hold and stop acquiring (call on shutdown). An update still in
        flight on another thread cannot leave a helper process behind."""
        with self._lock:
            self._closed = True
            if self._hold is not None:
                self._hold.release()
                self._hold = None
