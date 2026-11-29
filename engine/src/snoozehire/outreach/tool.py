"""The ``send_email`` MCP tool handler and its registration (ADR-0003, ADR-0006, S3, TM9).

A model run granted ``send_email`` can only name a ``contact_id`` and write the subject
and body. The recipient comes from the engine's contact record, scoped to the run's
member and opportunity (the per-job token claims, TM9); everything else is the same
:class:`~snoozehire.outreach.sender.OutreachSender` path the engine uses (allowlist,
suppression, caps, kill switch, idempotency). Free-text bodies also pass
:func:`~snoozehire.outreach.drafting.check_body` against the member's fact bank (QA1).

Note: the engine's own outreach pipeline does **not** go through a tool-capable run:
its draft step is tool-less and the engine sends the checked draft itself (S3).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from snoozehire.contracts.resume import ContactInfo, FactBankProvider
from snoozehire.contracts.tools import (
    SendEmailInput,
    SendEmailOutput,
    SendStatus,
    ToolContext,
    ToolName,
    ToolRegistry,
)

from .drafting import check_body
from .sender import OutreachSender, SendRequest

__all__ = ["SendEmailTool", "SenderLookup", "register_tools"]

type SenderLookup = Callable[[str], Awaitable[ContactInfo | None]]
"""Returns the member's own contact details (links and address allowed in a body)."""


class SendEmailTool:
    """Handler for :data:`ToolName.SEND_EMAIL` (``ToolHandler[SendEmailInput, SendEmailOutput]``)."""

    def __init__(
        self,
        sender: OutreachSender,
        *,
        fact_banks: FactBankProvider,
        member_contact: SenderLookup,
    ) -> None:
        self._sender = sender
        self._fact_banks = fact_banks
        self._member_contact = member_contact

    async def __call__(self, ctx: ToolContext, args: SendEmailInput, /) -> SendEmailOutput:
        """Send one email for the run's own member and opportunity only."""
        claims = ctx.claims
        if not claims.allows(ToolName.SEND_EMAIL):
            return SendEmailOutput(status=SendStatus.REFUSED, detail="send_email is not granted")
        if claims.opportunity_id is None:
            return SendEmailOutput(
                status=SendStatus.REFUSED, detail="send_email needs a job token for one opportunity"
            )
        fact_bank = await self._fact_banks.latest(claims.member_id)
        if fact_bank is None:
            return SendEmailOutput(status=SendStatus.REFUSED, detail="no fact bank for this member")
        me = await self._member_contact(claims.member_id)
        links = list(me.links.values()) if me else []
        emails = [str(me.email)] if me else []
        problems = check_body(
            f"{args.subject}\n{args.body}", fact_bank, allowed_links=links, allowed_emails=emails
        )
        if problems:
            return SendEmailOutput(
                status=SendStatus.REFUSED,
                detail="truthfulness check failed: " + "; ".join(problems[:5]),
            )
        return await self._sender.send(
            SendRequest(
                member_id=claims.member_id,
                opportunity_id=claims.opportunity_id,
                contact_id=args.contact_id,
                subject=args.subject,
                body=args.body,
                follow_up=args.follow_up,
                actor=f"driver:{claims.token_id}",
                reason=f"send_email tool call {ctx.request_id}".strip(),
            )
        )


def register_tools(registry: ToolRegistry, send_email: SendEmailTool) -> None:
    """Register the outreach tool handlers with the spine's registry."""
    registry.register(ToolName.SEND_EMAIL, send_email)
