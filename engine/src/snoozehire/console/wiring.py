"""How ``snoozehire console serve`` gets its dependencies.

The console only codes against protocols. The integrator registers a factory that builds
:class:`ConsoleDeps` from the real store, policy service, vault, spine and notifiers
(``set_deps_factory``); until then ``serve`` explains that it is not wired yet.
"""

from __future__ import annotations

import ipaddress
import os
from collections.abc import Callable
from pathlib import Path

from snoozehire.contracts.config import RunMode

from .context import ConsoleDeps
from .settings import ConsoleSettings, load_or_create_secret

__all__ = [
    "DATA_DIR_ENV",
    "TRUSTED_PROXIES_ENV",
    "ConsoleNotWired",
    "DepsFactory",
    "build_deps",
    "default_data_dir",
    "make_settings",
    "session_secret_path",
    "set_deps_factory",
    "token_path",
    "trusted_proxies_from_env",
]

DATA_DIR_ENV = "SNOOZEHIRE_DATA_DIR"
"""Overrides the per-OS data directory (ADR-0009)."""

TRUSTED_PROXIES_ENV = "SNOOZEHIRE_CONSOLE_TRUSTED_PROXIES"
"""Comma-separated peers whose Tailscale identity headers are trusted (server mode). The
installer sets it to the Docker gateway that host traffic arrives from."""


def trusted_proxies_from_env() -> tuple[str, ...] | None:
    """``$SNOOZEHIRE_CONSOLE_TRUSTED_PROXIES`` as IP addresses, or None when unset.

    Found live: compose set this, but nothing read it, so a server console trusted only
    127.0.0.1 and refused every member with 403."""
    raw = os.environ.get(TRUSTED_PROXIES_ENV, "").strip()
    if not raw:
        return None
    proxies: list[str] = []
    for part in raw.split(","):
        value = part.strip()
        try:
            proxies.append(str(ipaddress.ip_address(value)))
        except ValueError:
            msg = f"{TRUSTED_PROXIES_ENV}: {value!r} is not an IP address"
            raise ValueError(msg) from None
    return tuple(proxies)


DepsFactory = Callable[[ConsoleSettings], ConsoleDeps]

_factory: DepsFactory | None = None


class ConsoleNotWired(RuntimeError):
    """No dependency factory has been registered."""


def set_deps_factory(factory: DepsFactory | None) -> None:
    """Register (or clear, with None) the factory used by ``console serve``."""
    global _factory
    _factory = factory


def _default_factory() -> DepsFactory | None:
    """The engine's composition root (``snoozehire.app.console``), when installed."""
    try:
        from snoozehire.app.console import build_console_deps
    except ImportError:  # pragma: no cover - the app package ships with the engine
        return None
    return build_console_deps


def build_deps(settings: ConsoleSettings) -> ConsoleDeps:
    """Build the console's dependencies with the registered factory, or the engine's
    composition root when none was registered."""
    factory = _factory or _default_factory()
    if factory is None:
        msg = (
            "the console is not wired to the engine yet: register a factory with "
            "snoozehire.console.wiring.set_deps_factory()"
        )
        raise ConsoleNotWired(msg)
    return factory(settings)


def default_data_dir() -> Path:
    """``$SNOOZEHIRE_DATA_DIR`` or the per-OS user data directory."""
    override = os.environ.get(DATA_DIR_ENV, "").strip()
    if override:
        return Path(override)
    from platformdirs import user_data_dir

    return Path(user_data_dir("snoozehire", appauthor=False))


def token_path(data_dir: Path) -> Path:
    """Where the laptop console token lives (mode 0600)."""
    return data_dir / "console" / "token"


def session_secret_path(data_dir: Path) -> Path:
    """Where the session-signing key lives (mode 0600)."""
    return data_dir / "console" / "session_secret"


def make_settings(
    data_dir: Path, *, mode: RunMode = RunMode.LAPTOP, novnc_url_template: str | None = None
) -> ConsoleSettings:
    """Settings for ``serve``: per-install secrets are created on first use."""
    session_secret = load_or_create_secret(session_secret_path(data_dir))
    token = load_or_create_secret(token_path(data_dir)) if mode is RunMode.LAPTOP else None
    settings = ConsoleSettings(
        mode=mode,
        data_dir=data_dir,
        session_secret=session_secret,
        laptop_token=token,
        novnc_url_template=novnc_url_template,
    )
    proxies = trusted_proxies_from_env() if mode is RunMode.SERVER else None
    if proxies:
        settings = settings.model_copy(update={"trusted_proxies": proxies})
    return settings
