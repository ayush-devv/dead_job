"""Connection settings for the IMAP/SMTP mail connector (M1, M3, ADR-0006).

:class:`MailServerSettings` is derived from the member's :class:`MailConfig`. It adds the
transport security per protocol (implicit TLS on 993/465, STARTTLS on 587/143) and
refuses unencrypted connections to anything but a loopback host, so only the local fake
servers used in tests can run without TLS (SEC1).
"""

from __future__ import annotations

import ipaddress
from enum import StrEnum
from typing import Self

from pydantic import EmailStr, Field, model_validator

from snoozehire.contracts._base import ContractModel
from snoozehire.contracts.config import MailConfig

from .authn import DEFAULT_AUTHSERV_IDS

__all__ = [
    "DEFAULT_SENT_FOLDER",
    "MailServerSettings",
    "TransportSecurity",
    "is_loopback_host",
]

DEFAULT_SENT_FOLDER = "[Gmail]/Sent Mail"
"""Gmail's sent folder; SMTP sends through Gmail are saved there automatically."""


class TransportSecurity(StrEnum):
    """How a connection is protected."""

    TLS = "tls"
    """Implicit TLS (IMAPS 993, SMTPS 465)."""
    STARTTLS = "starttls"
    """Plain connect, then upgrade with STARTTLS (IMAP 143, SMTP 587)."""
    PLAIN = "plain"
    """No encryption. Allowed only for loopback hosts (the fake servers in tests)."""


_LOCAL_NAMES = frozenset({"localhost", "localhost.localdomain"})


def is_loopback_host(host: str) -> bool:
    """True when ``host`` is ``localhost`` or a loopback IP address."""
    name = host.strip().strip("[]").lower()
    if name in _LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _security_for_port(port: int, implicit: int) -> TransportSecurity:
    return TransportSecurity.TLS if port == implicit else TransportSecurity.STARTTLS


class MailServerSettings(ContractModel):
    """Everything the connector needs to reach one mailbox (M1, M3).

    ``app_password_secret`` names the vault secret; the password itself never appears in
    settings, logs or errors (SEC1).
    """

    address: EmailStr
    sender_address: EmailStr | None = Field(
        default=None,
        description="Optional separate From address (M3); must be a send-as alias of address.",
    )
    imap_host: str = Field(default="imap.gmail.com", min_length=1)
    imap_port: int = Field(default=993, ge=1, le=65535)
    imap_security: TransportSecurity = TransportSecurity.TLS
    smtp_host: str = Field(default="smtp.gmail.com", min_length=1)
    smtp_port: int = Field(default=465, ge=1, le=65535)
    smtp_security: TransportSecurity = TransportSecurity.TLS
    app_password_secret: str = Field(default="mail/app_password", min_length=1)
    sender_app_password_secret: str | None = Field(
        default=None,
        min_length=1,
        description="Vault secret of a separate sender mailbox (M3); None means send-as alias.",
    )
    inbox_folder: str = Field(default="INBOX", min_length=1)
    monitor_folder: str = Field(
        default="INBOX", min_length=1, description="Folder the job-mail monitor reads."
    )
    sent_folder: str = Field(default=DEFAULT_SENT_FOLDER, min_length=1)
    timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    otp_authserv_ids: tuple[str, ...] = Field(
        default=DEFAULT_AUTHSERV_IDS,
        min_length=1,
        description=(
            "Authserv-ids whose topmost Authentication-Results header is trusted for OTP "
            "mail (B4): the receiving server's own (Gmail: mx.google.com)."
        ),
    )

    @model_validator(mode="after")
    def _plain_only_on_loopback(self) -> Self:
        for proto, host, security in (
            ("imap", self.imap_host, self.imap_security),
            ("smtp", self.smtp_host, self.smtp_security),
        ):
            if security is TransportSecurity.PLAIN and not is_loopback_host(host):
                msg = (
                    f"{proto}: unencrypted connections are only allowed to localhost, not {host!r}"
                )
                raise ValueError(msg)
        if self.sender_app_password_secret is not None and self.sender_address is None:
            msg = "sender_app_password_secret needs a sender_address (M3)"
            raise ValueError(msg)
        return self

    def for_sending(self) -> MailServerSettings:
        """Settings for the SMTP login: the separate sender mailbox when it has its own
        app password, else the member's mailbox (send-as alias, M3)."""
        if self.sender_app_password_secret is None or self.sender_address is None:
            return self
        return self.model_copy(update={"address": self.sender_address})

    @property
    def from_address(self) -> str:
        """The address outgoing mail is sent from (M3)."""
        return str(self.sender_address or self.address)

    @property
    def message_id_domain(self) -> str:
        """Domain used in deterministic Message-IDs: the sender's mail domain."""
        return self.from_address.rpartition("@")[2].lower()

    @classmethod
    def from_config(cls, config: MailConfig) -> MailServerSettings:
        """Build settings from the member's validated :class:`MailConfig` (G1)."""
        if config.address is None:
            msg = "mail.address is not set"
            raise ValueError(msg)
        return cls(
            address=config.address,
            sender_address=config.sender_address,
            imap_host=config.imap_host,
            imap_port=config.imap_port,
            imap_security=_security_for_port(config.imap_port, 993),
            smtp_host=config.smtp_host,
            smtp_port=config.smtp_port,
            smtp_security=_security_for_port(config.smtp_port, 465),
            app_password_secret=config.app_password_secret,
            sender_app_password_secret=config.sender_app_password_secret,
        )
