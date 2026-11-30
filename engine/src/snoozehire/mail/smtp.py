"""SMTP sending over the standard library (O4, M3, ADR-0006).

:class:`StdlibSmtpTransport` reports *how* a send ended, because exactly-once sending
(R1) depends on it: a failure before or at ``DATA`` provably did not send (safe to retry
with the same idempotency key), while a dropped connection during or after ``DATA`` is
``uncertain`` and must never be retried blindly.
"""

from __future__ import annotations

import mimetypes
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import format_datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import SecretStr

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.connectors import OutgoingEmail

from .settings import MailServerSettings, TransportSecurity

__all__ = [
    "SmtpOutcome",
    "SmtpResult",
    "SmtpTransport",
    "StdlibSmtpTransport",
    "build_email",
    "resolve_attachment",
]

_MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024


class SmtpOutcome(StrEnum):
    """How one SMTP transaction ended."""

    SENT = "sent"
    NOT_SENT = "not_sent"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class SmtpResult:
    """Outcome plus a short, secret-free detail."""

    outcome: SmtpOutcome
    detail: str = ""


@runtime_checkable
class SmtpTransport(Protocol):
    """Sends one prepared message (sync; the connector runs it in a thread)."""

    def send(
        self, settings: MailServerSettings, password: SecretStr, message: EmailMessage
    ) -> SmtpResult:
        """Send ``message`` and report the outcome; never raises for SMTP errors."""
        ...

    def check(self, settings: MailServerSettings, password: SecretStr) -> SmtpResult:
        """Connect and log in only (health check, ON7)."""
        ...


def resolve_attachment(member_dir: Path, name: str) -> Path:
    """Resolve an attachment path inside the member's data dir, refusing anything that
    escapes it (S3: a model never picks arbitrary files)."""
    base = member_dir.resolve()
    path = (base / name).resolve()
    if not path.is_relative_to(base) or not path.is_file():
        msg = f"attachment {name!r} is not a file in the member directory"
        raise ValueError(msg)
    if path.stat().st_size > _MAX_ATTACHMENT_BYTES:
        msg = f"attachment {name!r} is larger than 10 MB"
        raise ValueError(msg)
    return path


def build_email(
    message: OutgoingEmail, *, from_address: str, member_dir: Path | None = None
) -> EmailMessage:
    """Build the RFC 5322 message. Header values with line breaks are refused by the
    email policy (header injection, S3) and raise ``ValueError``."""
    email = EmailMessage()
    email["From"] = from_address
    email["To"] = str(message.to)
    email["Subject"] = message.subject
    email["Date"] = format_datetime(utc_now())
    email["Message-ID"] = message.message_id
    if message.in_reply_to:
        email["In-Reply-To"] = message.in_reply_to
        email["References"] = message.in_reply_to
    email.set_content(message.body_text)
    if message.body_html:
        email.add_alternative(message.body_html, subtype="html")
    for name in message.attachments:
        if member_dir is None:
            msg = "attachments need the member directory"
            raise ValueError(msg)
        path = resolve_attachment(member_dir, name)
        ctype, _ = mimetypes.guess_type(path.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        email.add_attachment(
            path.read_bytes(), maintype=maintype, subtype=subtype, filename=path.name
        )
    return email


_NOT_SENT_ERRORS: tuple[type[Exception], ...] = (
    smtplib.SMTPRecipientsRefused,
    smtplib.SMTPSenderRefused,
    smtplib.SMTPDataError,
    smtplib.SMTPHeloError,
    smtplib.SMTPNotSupportedError,
)


class StdlibSmtpTransport:
    """:class:`SmtpTransport` using :mod:`smtplib` with implicit TLS, STARTTLS or (on
    loopback only, see :class:`MailServerSettings`) plain text."""

    def _connect(self, settings: MailServerSettings) -> smtplib.SMTP:
        timeout = settings.timeout_seconds
        if settings.smtp_security is TransportSecurity.TLS:
            return smtplib.SMTP_SSL(
                settings.smtp_host,
                settings.smtp_port,
                timeout=timeout,
                context=ssl.create_default_context(),
            )
        conn = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=timeout)
        if settings.smtp_security is TransportSecurity.STARTTLS:
            conn.starttls(context=ssl.create_default_context())
        return conn

    def _open(self, settings: MailServerSettings, password: SecretStr) -> smtplib.SMTP:
        conn = self._connect(settings)
        try:
            conn.login(str(settings.address), password.get_secret_value())
        except BaseException:
            _quit(conn)
            raise
        return conn

    def check(self, settings: MailServerSettings, password: SecretStr) -> SmtpResult:
        """Log in and quit."""
        try:
            conn = self._open(settings, password)
        except smtplib.SMTPAuthenticationError:
            return SmtpResult(SmtpOutcome.NOT_SENT, "smtp login failed (check the app password)")
        except (OSError, smtplib.SMTPException) as exc:
            return SmtpResult(SmtpOutcome.NOT_SENT, f"smtp connect failed: {type(exc).__name__}")
        _quit(conn)
        return SmtpResult(SmtpOutcome.SENT, "smtp login ok")

    def send(
        self, settings: MailServerSettings, password: SecretStr, message: EmailMessage
    ) -> SmtpResult:
        """Send; classify failures as not-sent (safe to retry) or uncertain."""
        try:
            conn = self._open(settings, password)
        except smtplib.SMTPAuthenticationError:
            return SmtpResult(SmtpOutcome.NOT_SENT, "smtp login failed (check the app password)")
        except (OSError, smtplib.SMTPException) as exc:
            return SmtpResult(SmtpOutcome.NOT_SENT, f"smtp connect failed: {type(exc).__name__}")
        try:
            refused = conn.send_message(message, from_addr=settings.from_address)
        except _NOT_SENT_ERRORS as exc:
            _quit(conn)
            return SmtpResult(
                SmtpOutcome.NOT_SENT, f"smtp refused the message: {type(exc).__name__}"
            )
        except (OSError, smtplib.SMTPException) as exc:
            _quit(conn)
            return SmtpResult(
                SmtpOutcome.UNCERTAIN, f"connection lost during send: {type(exc).__name__}"
            )
        _quit(conn)
        if refused:
            return SmtpResult(SmtpOutcome.NOT_SENT, "the recipient was refused")
        return SmtpResult(SmtpOutcome.SENT)


def _quit(conn: smtplib.SMTP) -> None:
    try:
        conn.quit()
    except (OSError, smtplib.SMTPException):
        conn.close()
