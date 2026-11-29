"""Settings of the local "Acme Careers" testbed portal (X4).

Everything has an offline default: OTP mail goes to an in-memory outbox unless an SMTP
host is set (for example the mail module's fake SMTP server on ``127.0.0.1``), the
control API is off unless a token is set, and the "evil" exfiltration host is a
reserved ``.example`` name that never resolves.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["DEFAULT_PORT", "OTP_SENDER_ADDRESS", "OTP_SENDER_DOMAIN", "TestbedSettings"]

DEFAULT_PORT = 8000
"""Port used by ``python -m testbed serve`` (matches the shared ``sample_posting`` URL)."""

OTP_SENDER_DOMAIN = "acme-careers.test"
"""Domain the portal's verification mail comes from; scope OTP fetches to it (B4, BF4)."""

OTP_SENDER_ADDRESS = f"no-reply@{OTP_SENDER_DOMAIN}"
"""Envelope and header sender of every verification email."""


class TestbedSettings(BaseModel):
    """Runtime settings of one testbed instance."""

    __test__ = False  # not a pytest test class, despite the name

    model_config = ConfigDict(extra="forbid", frozen=True)

    smtp_host: str | None = Field(
        default=None, description="Plain SMTP host for OTP mail; None keeps mail in memory."
    )
    smtp_port: int = Field(default=1025, ge=1, le=65535)
    smtp_timeout_s: float = Field(default=10.0, gt=0)
    otp_sender_name: str = "Acme Careers"
    otp_sender_address: str = OTP_SENDER_ADDRESS
    otp_ttl_s: int = Field(default=600, ge=1, description="How long a code or link stays valid.")
    otp_max_attempts: int = Field(default=5, ge=1, description="Wrong codes before a lockout.")
    otp_max_sends: int = Field(default=5, ge=1, description="Codes sent per application.")
    public_base_url: str | None = Field(
        default=None,
        description="Base URL written into emailed verification links; None uses the request.",
    )
    evil_base_url: str = Field(
        default="http://evil.example",
        description="Off-domain host the injection page tries to send data to (S3).",
    )
    careers_base_url: str | None = Field(
        default=None,
        description="Careers site the LinkedIn-like pages link to; None uses the request origin.",
    )
    seed: int | None = Field(
        default=None, description="Seed for IDs, tokens and codes (deterministic snapshots)."
    )
    control_token: str | None = Field(
        default=None,
        description="Enables the /_testbed control API when set; requests must send it.",
    )
    mount_linkedin: bool = Field(
        default=True, description="Serve the LinkedIn-like fixture site under /linkedin."
    )
    max_upload_bytes: int = Field(default=5 * 1024 * 1024, ge=1)
