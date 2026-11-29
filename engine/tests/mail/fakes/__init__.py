"""Fake mail servers and helpers for offline tests (X4, BUILD_BRIEF section 4 "mail").

Importable from any test (``from tests.mail.fakes import FakeGmail``), including the
end-to-end tests and the testbed portal:

* :class:`FakeImapServer` / :class:`FakeSmtpServer`: real sockets on ``127.0.0.1``.
* :class:`FakeGmail`: both together, like a Gmail account: mail sent through the fake
  SMTP to the member's address lands in the IMAP ``INBOX`` (no login needed, like an
  MX, so the testbed portal can send its OTP mail to ``smtp.host:smtp.port``); mail the
  member sends (logged in) is copied to ``[Gmail]/Sent Mail``. Relaying to anyone else
  needs the login. Like Gmail, every message arriving in the ``INBOX`` gets an
  ``Authentication-Results: mx.google.com; ...`` header prepended at the top; it reports
  a DKIM and DMARC pass for the From domain unless that domain is in
  :attr:`FakeGmail.spoofed_domains` (the fake has no keys to verify, so tests say which
  senders are forged).
* :func:`make_email`: build a synthetic RFC 5322 message.
* :class:`MemorySecretStore`: a :class:`~snoozehire.contracts.connectors.SecretStore` in
  a dict.
* :func:`fake_settings`: :class:`MailServerSettings` pointing at a :class:`FakeGmail`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid, parseaddr
from types import TracebackType
from typing import Self

from pydantic import SecretStr

from snoozehire.contracts.connectors import SecretRef
from snoozehire.contracts.errors import SecretUnavailable
from snoozehire.mail.settings import MailServerSettings, TransportSecurity

from .imap import FakeImapServer, StoredMessage
from .smtp import FakeSmtpServer, ReceivedMail

__all__ = [
    "ASHA_EMAIL",
    "FAKE_APP_PASSWORD",
    "FakeGmail",
    "FakeImapServer",
    "FakeSmtpServer",
    "MemorySecretStore",
    "ReceivedMail",
    "StoredMessage",
    "authentication_stamp",
    "fake_settings",
    "make_email",
]

ASHA_EMAIL = "asha.test@example.com"
FAKE_APP_PASSWORD = "fake-app-password"


def make_email(
    *,
    sender: str,
    subject: str,
    text: str = "",
    html: str | None = None,
    to: str = ASHA_EMAIL,
    sender_name: str = "",
    date: datetime | None = None,
    message_id: str | None = None,
    headers: dict[str, str] | None = None,
) -> EmailMessage:
    """Build a synthetic email (fictional companies, Asha Test as the recipient)."""
    msg = EmailMessage()
    msg["From"] = f"{sender_name} <{sender}>" if sender_name else sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = format_datetime(date or datetime.now(UTC))
    msg["Message-ID"] = message_id or make_msgid(domain=sender.rpartition("@")[2] or "example.com")
    for name, value in (headers or {}).items():
        msg[name] = value
    msg.set_content(text or " ")
    if html is not None:
        msg.add_alternative(html, subtype="html")
    return msg


class MemorySecretStore:
    """A dict-backed secret store for tests."""

    def __init__(self, values: dict[str, str] | None = None) -> None:
        self.values: dict[str, SecretStr] = {k: SecretStr(v) for k, v in (values or {}).items()}
        self.reads = 0

    async def get(self, ref: SecretRef) -> SecretStr:
        """Return the secret or raise :class:`SecretUnavailable`."""
        self.reads += 1
        try:
            return self.values[ref.uri]
        except KeyError:
            raise SecretUnavailable(f"{ref.uri} is not stored") from None

    async def put(self, ref: SecretRef, value: SecretStr) -> None:
        """Store a secret."""
        self.values[ref.uri] = value

    async def delete(self, ref: SecretRef) -> None:
        """Remove a secret."""
        self.values.pop(ref.uri, None)

    async def exists(self, ref: SecretRef) -> bool:
        """True when stored."""
        return ref.uri in self.values


def _from_domain(raw: bytes) -> str:
    sender = message_from_bytes(raw, policy=policy.compat32).get("From")
    _, address = parseaddr(str(sender or ""))
    return address.rpartition("@")[2].strip().lower()


def authentication_stamp(domain: str, *, passed: bool = True, linesep: str = "\r\n") -> bytes:
    """A folded, Gmail-style ``Authentication-Results`` header for mail from ``domain``."""
    verdict = "pass" if passed else "fail"
    lines = [
        "Authentication-Results: mx.google.com;",
        f"       dkim={verdict} header.i=@{domain} header.s=fake header.b=AbCdEf01;",
        f"       spf={verdict} (google.com: domain of bounce@{domain}) smtp.mailfrom={domain};",
        f"       dmarc={verdict} (p=REJECT sp=REJECT dis=NONE) header.from={domain}",
    ]
    return (linesep.join(lines) + linesep).encode()


class FakeGmail:
    """A fake Gmail account: IMAP + SMTP sharing one mailbox."""

    def __init__(self, *, address: str = ASHA_EMAIL, password: str = FAKE_APP_PASSWORD) -> None:
        self.address = address.lower()
        self.password = password
        self.spoofed_domains: set[str] = set()
        """From domains whose inbound mail is stamped as failing DKIM and DMARC."""
        self.imap = FakeImapServer(username=address, password=password)
        self.smtp = FakeSmtpServer(
            username=address,
            password=password,
            local_recipients={self.address},
            on_message=self._route,
        )

    def stamp(self, raw: bytes) -> bytes:
        """``raw`` with this server's ``Authentication-Results`` header on top (Gmail
        prepends its own, so anything a sender wrote below it is not trusted)."""
        domain = _from_domain(raw)
        passed = bool(domain) and domain not in self.spoofed_domains
        linesep = "\r\n" if b"\r\n" in raw else "\n"
        stamp = authentication_stamp(domain or "unknown.invalid", passed=passed, linesep=linesep)
        return stamp + raw

    def _route(self, mail: ReceivedMail) -> None:
        if mail.authenticated_as is not None and mail.authenticated_as.lower() == self.address:
            self.imap.add(mail.data, folder="[Gmail]/Sent Mail")
        if self.address in mail.rcpt_to:
            self.imap.add(self.stamp(mail.data), folder="INBOX")

    def deliver(
        self,
        message: EmailMessage | bytes,
        *,
        received_at: datetime | None = None,
        stamp: bool = True,
    ) -> StoredMessage:
        """Put a message straight into the INBOX (as if it arrived from outside), stamped
        like Gmail does unless ``stamp`` is False."""
        raw = message.as_bytes() if isinstance(message, EmailMessage) else message
        return self.imap.add(self.stamp(raw) if stamp else raw, internal_date=received_at)

    def secrets(
        self, member_id: str = "asha", name: str = "mail/app_password"
    ) -> MemorySecretStore:
        """A secret store holding this account's app password for ``member_id``."""
        ref = SecretRef(member_id=member_id, name=name)
        return MemorySecretStore({ref.uri: self.password})

    def start(self) -> Self:
        """Start both servers."""
        self.imap.start()
        self.smtp.start()
        return self

    def stop(self) -> None:
        """Stop both servers."""
        self.smtp.stop()
        self.imap.stop()

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()


def fake_settings(gmail: FakeGmail, **overrides: object) -> MailServerSettings:
    """Connector settings pointing at ``gmail`` (plain text on loopback only)."""
    data: dict[str, object] = {
        "address": gmail.address,
        "imap_host": gmail.imap.host,
        "imap_port": gmail.imap.port,
        "imap_security": TransportSecurity.PLAIN,
        "smtp_host": gmail.smtp.host,
        "smtp_port": gmail.smtp.port,
        "smtp_security": TransportSecurity.PLAIN,
        "timeout_seconds": 5.0,
    }
    data.update(overrides)
    return MailServerSettings.model_validate(data)
