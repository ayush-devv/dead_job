"""Texts an Android forwarder app mails to the member's mailbox (B4, SEC1).

Set up once: install an SMS-forwarding app on the phone and have it e-mail incoming texts
to the mailbox SnoozeHire reads, from a fixed address and with a fixed word in the
subject (for example ``[SMS]``). Both go in Settings → Phone codes. Mail counts only
when it comes from exactly that address, the mail server authenticated the sender's
domain, and the subject carries the word; SnoozeHire's own alerts never count. Nothing
is exposed on the network: the phone only sends mail.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from snoozehire.contracts.connectors import MailMessage, is_own_notice
from snoozehire.contracts.errors import SnoozeHireError

from .codes import TextMessage
from .source import TextsUnavailable

__all__ = ["ForwardedTextReader", "ReadsMailFrom"]


@runtime_checkable
class ReadsMailFrom(Protocol):
    """A mailbox that can return authenticated mail from one exact address."""

    async def fetch_mail_from(self, address: str, *, since: datetime) -> list[MailMessage]:
        """See :meth:`snoozehire.mail.connector.ImapSmtpConnector.fetch_mail_from`."""
        ...


class ForwardedTextReader:
    """Reads forwarded texts from the member's mailbox (see the module docstring)."""

    def __init__(self, mailbox: ReadsMailFrom, *, sender: str, marker: str) -> None:
        if not marker.strip():
            msg = "forwarded texts need a subject word"
            raise ValueError(msg)
        self._mailbox = mailbox
        self._sender = sender.strip().lower()
        self._marker = marker.strip().lower()

    @property
    def name(self) -> str:
        """For reports."""
        return "Texts forwarded to your mailbox"

    @property
    def poll_seconds(self) -> float:
        """A forwarded text takes a while to arrive by mail: every 15 seconds."""
        return 15.0

    async def texts_since(self, since: datetime) -> list[TextMessage]:
        """Forwarded texts received at or after ``since``."""
        try:
            messages = await self._mailbox.fetch_mail_from(self._sender, since=since)
        except SnoozeHireError:
            raise TextsUnavailable("the mailbox could not be read") from None
        return [
            TextMessage(m.received_at, f"{m.subject}\n{m.text}")
            for m in messages
            if self._marker in m.subject.lower() and not is_own_notice(m.subject)
        ]
