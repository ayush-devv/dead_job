"""Verification email of the testbed portal: message builders and delivery (B4, BF4).

The portal plays the third party here. It sends a code (or a link) the way real ATSs
do: plain SMTP, no TLS and no login, to whatever server the settings name. In the
end-to-end tests that is the mail module's fake SMTP server, which drops the mail into
the member's fake IMAP inbox; the engine then fetches and types the code itself.
Without an SMTP host the mail stays in a :class:`MemoryMailer`.
"""

from __future__ import annotations

import asyncio
import smtplib
import threading
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime, formataddr
from html import escape
from typing import Protocol, runtime_checkable

from .settings import OTP_SENDER_DOMAIN
from .signals import OTP_SUBJECT

__all__ = [
    "LINK_SUBJECT",
    "Mailer",
    "MemoryMailer",
    "OtpEmail",
    "SmtpMailer",
    "build_code_email",
    "build_link_email",
]

LINK_SUBJECT = "Confirm your email for Acme Careers"


@runtime_checkable
class Mailer(Protocol):
    """Delivers one email; raises ``OSError`` or ``smtplib.SMTPException`` on failure."""

    async def deliver(self, message: EmailMessage) -> None:
        """Send ``message``."""
        ...


class MemoryMailer:
    """Keeps delivered messages in memory (the default, fully offline)."""

    def __init__(self) -> None:
        """Start with an empty outbox."""
        self._lock = threading.Lock()
        self._messages: list[EmailMessage] = []

    async def deliver(self, message: EmailMessage) -> None:
        """Store ``message``."""
        with self._lock:
            self._messages.append(message)

    @property
    def messages(self) -> list[EmailMessage]:
        """Delivered messages, oldest first."""
        with self._lock:
            return list(self._messages)


class SmtpMailer:
    """Plain SMTP delivery (no TLS, no AUTH), like an ATS handing mail to an MX."""

    def __init__(self, host: str, port: int, *, timeout_s: float = 10.0) -> None:
        """Deliver to ``host:port``."""
        self.host = host
        self.port = port
        self.timeout_s = timeout_s

    def _send(self, message: EmailMessage) -> None:
        with smtplib.SMTP(self.host, self.port, timeout=self.timeout_s) as client:
            client.send_message(message)

    async def deliver(self, message: EmailMessage) -> None:
        """Send ``message`` without blocking the event loop."""
        await asyncio.to_thread(self._send, message)


@dataclass(frozen=True, slots=True)
class OtpEmail:
    """Everything needed to build one verification email."""

    to: str
    first_name: str
    job_title: str
    requisition_id: str
    sender_name: str
    sender_address: str
    sent_at: datetime
    message_token: str
    ttl_minutes: int

    def envelope(self, subject: str) -> EmailMessage:
        """A message with the headers set and no body yet."""
        message = EmailMessage()
        message["From"] = formataddr((self.sender_name, self.sender_address))
        message["To"] = self.to
        message["Subject"] = subject
        message["Date"] = format_datetime(self.sent_at)
        message["Message-ID"] = f"<{self.message_token}@{OTP_SENDER_DOMAIN}>"
        return message

    @property
    def greeting(self) -> str:
        """``Hi Asha,`` (or ``Hi,`` without a name)."""
        return f"Hi {self.first_name}," if self.first_name else "Hi,"


def build_code_email(details: OtpEmail, code: str) -> EmailMessage:
    """The code email. The code follows the phrase "verification code is" (B4)."""
    message = details.envelope(OTP_SUBJECT)
    text = (
        f"{details.greeting}\n\n"
        f"Your verification code is {code}.\n\n"
        f"Enter it on the Acme Careers application page for {details.job_title} "
        f"(requisition {details.requisition_id}). It expires in {details.ttl_minutes} "
        "minutes.\n\n"
        "If you did not start an application, you can ignore this email.\n\n"
        "Acme Careers Testbed\n"
    )
    html = (
        f"<p>{escape(details.greeting)}</p>"
        f"<p>Your verification code is <strong>{escape(code)}</strong>.</p>"
        f"<p>Enter it on the Acme Careers application page for {escape(details.job_title)}. "
        f"It expires in {details.ttl_minutes} minutes.</p>"
        "<p>Acme Careers Testbed</p>"
    )
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    return message


def build_link_email(details: OtpEmail, link: str) -> EmailMessage:
    """The link email: one verification link on the portal (B4, ``OtpKind.LINK``)."""
    message = details.envelope(LINK_SUBJECT)
    text = (
        f"{details.greeting}\n\n"
        "Confirm your email address to continue your Acme Careers application for "
        f"{details.job_title}. Open this verification link:\n\n"
        f"{link}\n\n"
        f"The link expires in {details.ttl_minutes} minutes.\n\n"
        "Acme Careers Testbed\n"
    )
    html = (
        f"<p>{escape(details.greeting)}</p>"
        "<p>Confirm your email address to continue your Acme Careers application for "
        f"{escape(details.job_title)}.</p>"
        f'<p><a href="{escape(link)}">Verify my email</a></p>'
        f"<p>The link expires in {details.ttl_minutes} minutes.</p>"
    )
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    return message
