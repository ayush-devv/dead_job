"""Well-known secret names, so every module points at the same vault entries (SEC1, TM3, BF4)."""

from __future__ import annotations

import re

from snoozehire.contracts.connectors import SecretRef

__all__ = [
    "CLAUDE_TOKEN",
    "LINKEDIN_SESSION",
    "MAIL_APP_PASSWORD",
    "WHATSAPP_TOKEN",
    "claude_token",
    "clean_host",
    "portal_authenticator",
    "portal_password",
    "secret_ref",
]

CLAUDE_TOKEN = "claude/token"  # noqa: S105 - a vault entry name, not a secret
"""The member's own Claude Code token from ``claude setup-token`` (TM3)."""
MAIL_APP_PASSWORD = "mail/app_password"  # noqa: S105 - a vault entry name
"""The Gmail app password (M1); matches ``MailConfig.app_password_secret``."""
LINKEDIN_SESSION = "linkedin/session"
"""The LinkedIn session state, if exported from the browser profile (S3)."""
WHATSAPP_TOKEN = "whatsapp/token"  # noqa: S105 - a vault entry name
"""The WhatsApp Cloud API token (E6, server only)."""

_HOST = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)


def secret_ref(member_id: str, name: str) -> SecretRef:
    """A reference to ``name`` in ``member_id``'s vault."""
    return SecretRef(member_id=member_id, name=name)


def claude_token(member_id: str) -> SecretRef:
    """The member's Claude Code token (TM3)."""
    return secret_ref(member_id, CLAUDE_TOKEN)


def clean_host(host: str) -> str:
    """``host`` lower-cased, without a trailing dot or a port; raises ValueError when it
    is not a host name (BF4: portal accounts are kept per host)."""
    clean = host.strip().lower().rstrip(".")
    clean = clean.split(":", 1)[0]
    if not _HOST.fullmatch(clean):
        msg = f"not a valid host name: {host!r}"
        raise ValueError(msg)
    return clean


def portal_password(member_id: str, host: str) -> SecretRef:
    """The password of the member's account on ``host`` (BF4, B3, B5)."""
    return secret_ref(member_id, f"portal/{clean_host(host)}/password")


def portal_authenticator(member_id: str, host: str) -> SecretRef:
    """The authenticator setup key of the member's account on ``host`` (opt-in, B5)."""
    return secret_ref(member_id, f"portal/{clean_host(host)}/totp")
