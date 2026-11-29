"""Turn raw RFC 5322 bytes into :class:`MailMessage` (E3, S3).

Everything parsed here is untrusted text (S3). Only a fixed set of headers is kept, HTML
is reduced to text without running anything, and a message without a ``Message-ID`` gets
a stable ID derived from its content (never an IMAP sequence number or bare UID, which
can change).
"""

from __future__ import annotations

import hashlib
import html as html_lib
import re
from datetime import UTC, datetime
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr, parsedate_to_datetime

from snoozehire.contracts.connectors import MailMessage

__all__ = [
    "KEPT_HEADERS",
    "address_domain",
    "domain_matches",
    "html_to_text",
    "parse_message",
    "parse_raw",
    "stable_message_id",
]

KEPT_HEADERS: tuple[str, ...] = (
    "Auto-Submitted",
    "X-Autoreply",
    "X-Autorespond",
    "Precedence",
    "In-Reply-To",
    "References",
    "List-Unsubscribe",
    "List-Id",
    "Reply-To",
    "Return-Path",
)
"""Headers copied into :attr:`MailMessage.headers`; everything else is dropped."""

_MAX_TEXT = 100_000
_TAGS = re.compile(r"<[^>]+>")
_DROP_BLOCKS = re.compile(r"<(style|script|head)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_BREAKS = re.compile(r"<\s*(br|/p|/div|/tr|/li|/h[1-6])\b[^>]*>", re.IGNORECASE)
_SPACES = re.compile(r"[ \t\r\f\v]+")
_BLANK_LINES = re.compile(r"\n\s*\n+")


def html_to_text(markup: str) -> str:
    """Reduce HTML to readable text: drop scripts and styles, keep line breaks, unescape
    entities. Nothing is executed or fetched (S3)."""
    text = _DROP_BLOCKS.sub(" ", markup)
    text = _BREAKS.sub("\n", text)
    text = _TAGS.sub(" ", text)
    text = html_lib.unescape(text)
    lines = [_SPACES.sub(" ", line).strip() for line in text.split("\n")]
    return _BLANK_LINES.sub("\n", "\n".join(line for line in lines if line)).strip()


def address_domain(address: str) -> str:
    """The lower-case domain of an email address, or ``""``."""
    _, addr = parseaddr(address)
    return (addr or address).rpartition("@")[2].strip().strip(">").lower()


def domain_matches(domain: str, allowed: str) -> bool:
    """Exact domain match or a subdomain of ``allowed``; ``lever.co`` never matches
    ``clever.co`` (IMAP ``FROM`` search is only a substring match)."""
    domain = domain.strip().lower().rstrip(".")
    allowed = allowed.strip().lower().lstrip("@").rstrip(".")
    return bool(allowed) and (domain == allowed or domain.endswith("." + allowed))


def stable_message_id(raw_headers: str, received_at: datetime) -> str:
    """A deterministic ID for a message that has no ``Message-ID`` header."""
    digest = hashlib.sha256(f"{received_at.isoformat()}\n{raw_headers}".encode()).hexdigest()
    return f"<sh-{digest[:32]}@snoozehire.local>"


def _header(msg: EmailMessage, name: str) -> str:
    value = msg.get(name)
    return " ".join(str(value).split()) if value is not None else ""


def _received_at(msg: EmailMessage, fallback: datetime | None) -> datetime:
    raw = msg.get("Date")
    parsed: datetime | None = None
    if raw is not None:
        try:
            parsed = parsedate_to_datetime(str(raw))
        except (TypeError, ValueError, IndexError):
            parsed = None
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    if fallback is not None and (
        parsed is None or abs((parsed - fallback).total_seconds()) > 86_400
    ):
        # INTERNALDATE (when the server received it) wins over a missing or wild Date header.
        return fallback
    return parsed or datetime.now(UTC)


def _part_text(part: EmailMessage) -> str:
    try:
        content = part.get_content()
    except (LookupError, ValueError, AssertionError):
        payload = part.get_payload(decode=True)
        content = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else ""
    return content if isinstance(content, str) else ""


def _bodies(msg: EmailMessage) -> tuple[str, str | None]:
    plain_part = msg.get_body(preferencelist=("plain",))
    html_part = msg.get_body(preferencelist=("html",))
    html = _part_text(html_part)[:_MAX_TEXT] if isinstance(html_part, EmailMessage) else None
    if isinstance(plain_part, EmailMessage):
        text = _part_text(plain_part)
    elif html is not None:
        text = html_to_text(html)
    else:
        text = ""
    return text.strip()[:_MAX_TEXT], html


def parse_message(msg: EmailMessage, *, internal_date: datetime | None = None) -> MailMessage:
    """Convert a parsed email into a :class:`MailMessage` (untrusted content, S3)."""
    received_at = _received_at(msg, internal_date)
    from_name, from_addr = parseaddr(_header(msg, "From"))
    message_id = _header(msg, "Message-ID")
    if not message_id:
        raw_headers = "\n".join(f"{k}: {v}" for k, v in msg.items())
        message_id = stable_message_id(raw_headers, received_at)
    text, html = _bodies(msg)
    headers = {name: _header(msg, name) for name in KEPT_HEADERS if msg.get(name) is not None}
    thread = headers.get("References", "").split(" ")[0] or headers.get("In-Reply-To") or None
    recipients = [
        addr for _, addr in getaddresses([_header(msg, "To"), _header(msg, "Cc")]) if addr
    ]
    return MailMessage(
        message_id=message_id,
        thread_id=thread,
        from_address=from_addr.lower(),
        from_name=from_name,
        to=recipients,
        subject=_header(msg, "Subject")[:998],
        received_at=received_at,
        text=text,
        html=html,
        headers=headers,
    )


def parse_raw(raw: bytes, *, internal_date: datetime | None = None) -> MailMessage:
    """Parse raw RFC 5322 bytes (as fetched with ``BODY.PEEK[]``) into a :class:`MailMessage`."""
    return parse_message(
        message_from_bytes(raw, policy=policy.default), internal_date=internal_date
    )
