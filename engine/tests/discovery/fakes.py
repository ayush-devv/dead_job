"""Test doubles for discovery tests: a fake mailbox."""

from __future__ import annotations

from dataclasses import dataclass, field

from snoozehire.contracts.connectors import (
    ConnectorHealth,
    MailFilter,
    MailMessage,
    OtpRequest,
    OtpResult,
    OutgoingEmail,
    SendResult,
)


@dataclass
class FakeMailbox:
    """A :class:`~snoozehire.contracts.connectors.MailConnector` holding messages in memory.

    ``fetch_job_mail`` honours the sender and date filter like the real connector; OTP
    and send are not used by discovery and fail loudly.
    """

    messages: list[MailMessage] = field(default_factory=list[MailMessage])
    filters: list[MailFilter] = field(default_factory=list[MailFilter])
    fail: Exception | None = None
    honour_filter: bool = True

    @property
    def name(self) -> str:
        return "fake_mailbox"

    async def fetch_otp(self, request: OtpRequest) -> OtpResult:
        del request
        raise AssertionError("discovery must never fetch OTPs")

    async def fetch_job_mail(self, mail_filter: MailFilter) -> list[MailMessage]:
        self.filters.append(mail_filter)
        if self.fail is not None:
            raise self.fail
        if not self.honour_filter:
            return list(self.messages)
        senders = {s.lower() for s in mail_filter.sender_addresses}
        return [
            m
            for m in self.messages
            if m.received_at >= mail_filter.since
            and (not senders or m.from_address.lower() in senders)
        ][: mail_filter.max_messages]

    async def send(self, message: OutgoingEmail) -> SendResult:
        del message
        raise AssertionError("discovery must never send mail")

    async def health(self) -> ConnectorHealth:
        return ConnectorHealth(name=self.name, ok=True)
