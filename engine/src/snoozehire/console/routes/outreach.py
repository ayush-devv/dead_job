"""The member's outreach emails: drafts waiting for sending to be turned on, and what was
sent (O3, O4). Read-only.

Found live: with ``autonomy.outreach_send`` off, the pipeline drafts and stores each
email but nothing showed it, so the member could not review drafts before allowing real
sends. Every stored draft goes out on the next outreach run once sending is turned on,
which the page says plainly. Subjects and bodies are model-written from the member's
fact bank; they are shown escaped like all other text.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePath

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from snoozehire.outreach.models import MessageStatus, OutreachMessage

from ..auth import CurrentUser, verify_csrf
from ..context import get_console
from ..web import render

__all__ = ["router"]

router = APIRouter(dependencies=[Depends(verify_csrf)])

_ORDER = {
    MessageStatus.DRAFT: 0,
    MessageStatus.UNCERTAIN: 1,
    MessageStatus.FAILED: 2,
    MessageStatus.SENDING: 3,
    MessageStatus.DRY_RUN: 4,
    MessageStatus.BOUNCED: 5,
    MessageStatus.SENT: 6,
}
_LABELS = {
    MessageStatus.DRAFT: "Draft (not sent)",
    MessageStatus.UNCERTAIN: "May have been sent: check your Sent folder",
    MessageStatus.FAILED: "Failed",
    MessageStatus.SENDING: "Sending",
    MessageStatus.DRY_RUN: "Dry run (not sent)",
    MessageStatus.BOUNCED: "Bounced",
    MessageStatus.SENT: "Sent",
}


@dataclass(frozen=True, slots=True)
class OutreachRow:
    """One email as the page shows it."""

    status: MessageStatus
    status_label: str
    to: str
    contact_name: str
    contact_company: str
    subject: str
    body: str
    follow_up: bool
    attachments: list[str]
    job: str
    when: datetime
    detail: str


async def _row(request: Request, member_id: str, message: OutreachMessage) -> OutreachRow:
    deps = get_console(request).deps
    assert deps.outreach is not None  # noqa: S101 - the route checks it
    contact = await deps.outreach.get_contact(member_id, message.contact_id)
    job = ""
    if message.opportunity_id:
        opp = await deps.store.get(member_id, message.opportunity_id)
        if opp is not None:
            job = f"{opp.posting.title} at {opp.posting.company}"
    return OutreachRow(
        status=message.status,
        status_label=_LABELS.get(message.status, message.status.value),
        to=str(message.to),
        contact_name=contact.name if contact else "",
        contact_company=contact.company if contact else "",
        subject=message.subject,
        body=message.body_text,
        follow_up=message.sequence > 0,
        attachments=[PurePath(path).name for path in message.attachments],
        job=job,
        when=message.sent_at or message.created_at,
        detail=message.detail,
    )


@router.get("/outreach")
async def outreach_page(request: Request, principal: CurrentUser) -> Response:
    """Drafts first (newest first), then everything else."""
    deps = get_console(request).deps
    config = await deps.configs.load(principal.member_id)
    sending_on = bool(config and config.autonomy.outreach_send)
    rows: list[OutreachRow] = []
    if deps.outreach is not None:
        messages = await deps.outreach.list_messages(principal.member_id)
        messages.sort(key=lambda m: m.sent_at or m.created_at, reverse=True)
        messages.sort(key=lambda m: _ORDER.get(m.status, 9))
        rows = [await _row(request, principal.member_id, m) for m in messages]
    drafts = sum(1 for r in rows if r.status is MessageStatus.DRAFT)
    context: dict[str, object] = {
        "rows": rows,
        "drafts": drafts,
        "sending_on": sending_on,
        "available": deps.outreach is not None,
    }
    return render(request, "outreach.html", context, principal=principal)
