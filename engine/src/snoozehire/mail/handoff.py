"""OTP hand-off from the mailbox to the browser, inside the engine (B4, BF4, SEC1,
ADR-0006, ADR-0007).

The browser module implements the ``fill_otp`` tool by calling :meth:`OtpHandoff.fill`
with an :class:`OtpSink` that types into the page. The code or link goes straight from
the connector to the sink as a :class:`SecretStr`; the tool output
(:class:`FillOtpOutput`) only says what happened, so the model never sees it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable
from urllib.parse import urlsplit

from pydantic import SecretStr

from snoozehire.contracts._base import MemberId, OpportunityId, utc_now
from snoozehire.contracts.connectors import MailConnector, OtpRequest
from snoozehire.contracts.errors import SecretUnavailable, SnoozeHireError
from snoozehire.contracts.jobs import PortalKind
from snoozehire.contracts.tools import FillOtpOutput, FillOtpStatus, OtpKind

from .otp import otp_sender_domains

__all__ = ["OtpHandoff", "OtpSink", "build_otp_request"]


@runtime_checkable
class OtpSink(Protocol):
    """Where the engine puts the secret: the browser field or a navigation."""

    async def type_code(self, code: SecretStr) -> None:
        """Type ``code`` into the OTP field (never with Enter, ADR-0005)."""
        ...

    async def open_link(self, link: SecretStr) -> None:
        """Open the verification ``link`` (domain pinning still applies)."""
        ...


def build_otp_request(
    member_id: MemberId,
    opportunity_id: OpportunityId,
    *,
    portal: PortalKind,
    apply_url: str | None,
    kind: OtpKind = OtpKind.CODE,
    form_id: str = "",
    requested_at: datetime | None = None,
    extra_sender_domains: tuple[str, ...] = (),
    window_seconds: int = 300,
) -> OtpRequest:
    """An :class:`OtpRequest` scoped to the portal's known senders plus the apply host's
    domain (B4). Raises ``ValueError`` when no sender domain is known: never search the
    whole mailbox."""
    host = urlsplit(apply_url).hostname if apply_url else None
    domains = otp_sender_domains(portal, host)
    domains.extend(d for d in extra_sender_domains if d not in domains)
    if not domains:
        msg = "no OTP sender domain is known for this portal; pass extra_sender_domains"
        raise ValueError(msg)
    return OtpRequest(
        member_id=member_id,
        opportunity_id=opportunity_id,
        sender_domains=domains,
        requested_at=requested_at or utc_now(),
        window_seconds=window_seconds,
        kind=kind,
        form_id=form_id,
    )


class OtpHandoff:
    """Fetch the OTP through the (policy-gated) connector and hand it to the sink."""

    def __init__(self, connector: MailConnector) -> None:
        self._connector = connector

    async def fill(self, request: OtpRequest, sink: OtpSink) -> FillOtpOutput:
        """Fetch and enter the OTP. The output never contains the code or link."""
        try:
            result = await self._connector.fetch_otp(request)
        except SecretUnavailable:
            return FillOtpOutput(
                status=FillOtpStatus.REFUSED, reads_used=0, detail="mail is not connected"
            )
        except SnoozeHireError as exc:  # kill switch, pause, autonomy off, read budget
            return FillOtpOutput(status=FillOtpStatus.REFUSED, reads_used=0, detail=exc.code)
        if not result.found:
            return FillOtpOutput(
                status=FillOtpStatus.NOT_FOUND,
                reads_used=result.reads_used,
                detail="no code arrived from the expected sender; park the job (needs_code)",
            )
        if request.kind is OtpKind.CODE and result.code is not None:
            await sink.type_code(result.code)
            return FillOtpOutput(status=FillOtpStatus.FILLED, reads_used=result.reads_used)
        if result.link is not None:
            await sink.open_link(result.link)
            return FillOtpOutput(status=FillOtpStatus.LINK_OPENED, reads_used=result.reads_used)
        return FillOtpOutput(status=FillOtpStatus.NOT_FOUND, reads_used=result.reads_used)
