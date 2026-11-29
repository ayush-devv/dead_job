"""Console runtime settings (TM5, SEC4, ADR-0007 control 6).

Two modes:

* **Laptop** (default): bound to localhost; a per-install token, exchanged once for a
  session cookie, proves the browser belongs to the person who installed SnoozeHire.
  Host headers are pinned to localhost names (DNS-rebinding protection).
* **Server**: served only through ``tailscale serve``. Members are identified by the
  ``Tailscale-User-Login`` header, which is trusted **only** when the TCP peer is one of
  ``trusted_proxies`` (the local ``tailscale serve`` proxy). Cookies are ``Secure``.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from snoozehire.contracts._base import MemberId
from snoozehire.contracts.config import RunMode

from .reserved import is_reserved

__all__ = [
    "LAPTOP_HOSTS",
    "ConsoleSettings",
    "load_or_create_secret",
]

LAPTOP_HOSTS: tuple[str, ...] = ("127.0.0.1", "localhost")
"""Host headers accepted in laptop mode."""

_LOCAL = frozenset({"127.0.0.1", "localhost", "::1"})


class ConsoleSettings(BaseModel):
    """How the console authenticates, binds and protects itself."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: RunMode = RunMode.LAPTOP
    data_dir: Path | None = Field(
        default=None, description="The SnoozeHire data directory; None uses the default."
    )
    session_secret: SecretStr
    laptop_token: SecretStr | None = None
    laptop_member_id: MemberId = "local"
    laptop_display_name: str = Field(default="You", min_length=1, max_length=100)
    allowed_hosts: tuple[str, ...] | None = Field(
        default=None, description="Host headers to accept; None picks the mode default."
    )
    trusted_proxies: tuple[str, ...] = Field(
        default=("127.0.0.1", "::1"),
        description="Peers whose Tailscale identity headers are trusted (server mode).",
    )
    identity_header: str = "Tailscale-User-Login"
    name_header: str = "Tailscale-User-Name"
    secure_cookies: bool | None = Field(default=None, description="None: on in server mode.")
    session_max_age_seconds: int = Field(default=12 * 3600, ge=300, le=30 * 86_400)
    login_max_attempts: int = Field(default=5, ge=1, le=100)
    login_window_seconds: int = Field(default=300, ge=10, le=86_400)
    max_upload_bytes: int = Field(default=5 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024)
    novnc_url_template: str | None = Field(
        default=None,
        description="Per-member noVNC sign-in view, e.g. "
        "'https://snoozehire.example.ts.net:6080/vnc.html?path=members/{member_id}'.",
    )

    @field_validator("session_secret")
    @classmethod
    def _long_secret(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < 32:
            msg = "session_secret must be at least 32 characters"
            raise ValueError(msg)
        return value

    @field_validator("novnc_url_template")
    @classmethod
    def _novnc_scheme(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = urlsplit(value.replace("{member_id}", "member"))
        local_http = parts.scheme == "http" and (parts.hostname or "") in _LOCAL
        if parts.scheme != "https" and not local_http:
            msg = "novnc_url_template must be https (plain http only on localhost)"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _mode_requirements(self) -> Self:
        if is_reserved(self.laptop_member_id):
            msg = f"laptop_member_id {self.laptop_member_id!r} is reserved by SnoozeHire"
            raise ValueError(msg)
        if self.mode is RunMode.LAPTOP:
            token = self.laptop_token.get_secret_value() if self.laptop_token else ""
            if len(token) < 24:
                msg = "laptop mode needs a laptop_token of at least 24 characters"
                raise ValueError(msg)
        return self

    @property
    def hosts(self) -> tuple[str, ...]:
        """The Host headers accepted by the console."""
        if self.allowed_hosts is not None:
            return self.allowed_hosts
        return LAPTOP_HOSTS if self.mode is RunMode.LAPTOP else ("*",)

    @property
    def cookies_secure(self) -> bool:
        """Whether cookies carry the ``Secure`` flag (HTTPS only, SEC4)."""
        if self.secure_cookies is not None:
            return self.secure_cookies
        return self.mode is RunMode.SERVER

    def novnc_url(self, member_id: MemberId) -> str | None:
        """The member's noVNC sign-in URL, if a template is configured."""
        if self.novnc_url_template is None:
            return None
        return self.novnc_url_template.replace("{member_id}", member_id)

    def frame_origin(self) -> str | None:
        """The origin the CSP must allow in ``frame-src`` for the sign-in view."""
        if self.novnc_url_template is None:
            return None
        parts = urlsplit(self.novnc_url_template.replace("{member_id}", "member"))
        return f"{parts.scheme}://{parts.netloc}"


def load_or_create_secret(path: Path, *, nbytes: int = 32) -> SecretStr:
    """Read a per-install secret from ``path``, creating it (mode 0600) on first use.

    Used for the laptop token and the session-signing key. The value is never printed
    or logged (SEC1).
    """
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return SecretStr(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_urlsafe(nbytes)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(value)
    return SecretStr(value)
