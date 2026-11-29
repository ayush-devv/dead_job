"""Outreach settings resolved from the member's config (G1, O4, O5, O7, S6, H4, M3)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.errors import ConfigError

from .models import email_domain

__all__ = ["OutreachSettings"]


@dataclass(frozen=True, slots=True)
class OutreachSettings:
    """Everything the outreach send path needs from the config.

    Caps themselves (emails per day, contacts per company) are enforced by the policy
    service from the same config; these are the knobs the sender applies itself.
    """

    campaign: str
    sender_domain: str
    """Domain used in deterministic Message-IDs (ADR-0006)."""
    follow_up_days: int = 5
    send_follow_up: bool = True
    require_genuineness: bool = True
    spacing_min_s: float = 45.0
    spacing_max_s: float = 90.0
    bounce_pause_rate: float = 0.05
    bounce_min_sample: int = 20
    """Bounce rate is bounces / max(recent sends, this), so one early bounce never trips it."""
    bounce_window: int = 50
    """How many recent sends the bounce rate looks at."""
    dry_run: bool = False
    lock_dir: Path | None = None
    """Directory for the cross-process single-run send lock; None uses only an in-process lock."""
    enabled: bool = True

    def __post_init__(self) -> None:
        if self.spacing_min_s < 0 or self.spacing_max_s < self.spacing_min_s:
            msg = "spacing must satisfy 0 <= spacing_min_s <= spacing_max_s"
            raise ValueError(msg)
        if not self.sender_domain or "." not in self.sender_domain:
            msg = f"sender_domain {self.sender_domain!r} is not a domain"
            raise ValueError(msg)

    @classmethod
    def from_config(
        cls, config: SnoozeHireConfig, *, lock_dir: Path | None = None
    ) -> OutreachSettings:
        """Resolve settings for ``config``; needs a mail address for the Message-ID domain."""
        sender = config.mail.sender_address or config.mail.address
        if sender is None:
            msg = "outreach needs mail.address (or mail.sender_address) to send email"
            raise ConfigError(msg, ["mail.address is not set"])
        return cls(
            campaign=config.outreach.campaign,
            sender_domain=email_domain(str(sender)),
            follow_up_days=config.caps.follow_up_days,
            send_follow_up=config.outreach.send_follow_up,
            require_genuineness=config.outreach.require_genuineness_check,
            spacing_min_s=float(config.caps.email_spacing_seconds_min),
            spacing_max_s=float(config.caps.email_spacing_seconds_max),
            bounce_pause_rate=config.caps.bounce_pause_rate,
            dry_run=config.dry_run,
            lock_dir=lock_dir,
            enabled=config.outreach.enabled,
        )
