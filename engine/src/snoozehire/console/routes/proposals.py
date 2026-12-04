"""Learned proposals: what the engine proposed after its own runs, for the member to
accept or reject (X6: never applied silently; S3: code is never patched).

* A **playbook** (how a site's application flow goes, from a run that parked): Accept
  installs it for this member, and later runs on that site load it.
* An **adapter** (a scripted flow, from a run that submitted): Accept only marks it
  accepted; the diff is for a developer to review and add to the code base.

Every action looks the proposal up with the signed-in member's ID (TM2).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from snoozehire.browser.proposal_book import is_playbook, proposal_source
from snoozehire.contracts.adapters import AdapterProposal

from ..audit import audit
from ..auth import CurrentUser, verify_csrf
from ..context import get_console
from ..web import flash, form_str, render, see_other

__all__ = ["ProposalRow", "router"]

router = APIRouter(dependencies=[Depends(verify_csrf)])


@dataclass(frozen=True, slots=True)
class ProposalRow:
    """One proposal as the page shows it."""

    id: str
    site: str
    kind: str
    summary: str
    preview: str
    diff: str
    status: str
    created_at: datetime


def _row(proposal: AdapterProposal) -> ProposalRow:
    playbook = is_playbook(proposal)
    steps = len(proposal.trace)
    if playbook:
        summary = f"A playbook for {proposal.portal_host}: {steps} observed step(s) from a run that parked."
    else:
        summary = f"A scripted adapter for {proposal.portal_host}: {steps} step(s) from a run that submitted."
    return ProposalRow(
        id=proposal.id,
        site=proposal.portal_host,
        kind="playbook" if playbook else "adapter",
        summary=summary,
        preview=proposal_source(proposal),
        diff=proposal.diff,
        status=proposal.status.value,
        created_at=proposal.created_at,
    )


@router.get("/proposals")
async def proposals_page(request: Request, principal: CurrentUser) -> Response:
    """Every proposal of the member, undecided first, newest first."""
    book = get_console(request).deps.proposals
    found = await asyncio.to_thread(book.for_member, principal.member_id) if book else []
    rows = [_row(p) for p in found]
    rows.sort(key=lambda r: r.status != "proposed")  # stable: newest first within each
    return render(
        request,
        "proposals.html",
        {"rows": rows, "available": book is not None},
        principal=principal,
    )


@router.post("/proposals/{proposal_id}/decide")
async def decide(request: Request, principal: CurrentUser, proposal_id: str) -> Response:
    """Accept or reject one proposal."""
    book = get_console(request).deps.proposals
    if book is None:
        raise HTTPException(status_code=404)
    form = await request.form()
    action = form_str(form, "action")
    if action not in {"accept", "reject"}:
        raise HTTPException(status_code=400, detail="unknown action")
    member = principal.member_id
    found = await asyncio.to_thread(book.get, member, proposal_id[:64])
    if found is None:
        raise HTTPException(status_code=404)
    try:
        decided = await asyncio.to_thread(book.decide, member, found.id, accept=action == "accept")
    except (OSError, ValueError) as exc:
        await audit(
            request, principal, f"console.proposal.{action}", target=found.id, outcome="failed"
        )
        flash(request, f"Could not do that: {str(exc)[:200]}", "error")
        return see_other("/proposals")
    playbook = is_playbook(decided)
    await audit(
        request,
        principal,
        f"console.proposal.{action}",
        target=decided.id,
        details={"site": decided.portal_host, "kind": "playbook" if playbook else "adapter"},
    )
    if action == "reject":
        message = f"Rejected the proposal for {decided.portal_host}."
    elif playbook:
        message = f"Installed the playbook for {decided.portal_host}: the next runs there use it."
    else:
        message = (
            f"Marked the adapter for {decided.portal_host} accepted. Nothing was changed in "
            "the code: a developer adds it from the diff below."
        )
    flash(request, message, "ok")
    return see_other("/proposals")
