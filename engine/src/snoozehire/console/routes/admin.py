"""Admin: members, run health in aggregate, server health, the global kill switch and
the version (TM6, H7, ON7, SEC4).

An admin never sees a member's secrets or private data (TM6): this page shows counts and
switch states per member, never companies, roles, resumes or messages, and there is no
route that reads a secret back. (Honest limit, ADR-0007: root on the host can still reach
the key file; this is an application-level guarantee.)
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import ValidationError

import snoozehire
from snoozehire.contracts.config import MemberInfo, MemberRole
from snoozehire.contracts.jobs import LifecycleState
from snoozehire.contracts.policy import ModuleName

from ..audit import audit
from ..auth import AdminUser, verify_csrf
from ..context import get_console
from ..sheet import member_opportunities
from ..web import flash, form_bool, form_str, render, see_other

__all__ = ["GLOBAL_PROBE_MEMBER", "MemberHealth", "router"]

router = APIRouter(dependencies=[Depends(verify_csrf)])

GLOBAL_PROBE_MEMBER = "snoozehire-global-probe"
"""A member ID that never has its own switch, so ``is_engaged`` on it reports the global
kill switch alone (the KillSwitch contract has no direct global query)."""


@dataclass(frozen=True, slots=True)
class MemberHealth:
    """Run health of one member: switch states and counts, never job details (TM6)."""

    member: MemberInfo
    killed: bool
    paused: list[str]
    parked: int
    unknown: int
    applied: int


@router.get("/admin")
async def admin_page(request: Request, principal: AdminUser) -> Response:
    """Members, per-member run health (counts only) and connector health."""
    deps = get_console(request).deps
    rows: list[MemberHealth] = []
    for member in await deps.members.list_members():
        opportunities = await member_opportunities(deps.store, member.id)
        rows.append(
            MemberHealth(
                member=member,
                killed=await deps.policy.kill_switch.is_engaged(member.id),
                paused=[
                    m.value for m in ModuleName if await deps.policy.paused_reason(member.id, m)
                ],
                parked=sum(1 for o in opportunities if o.is_parked),
                unknown=sum(1 for o in opportunities if o.state is LifecycleState.UNKNOWN),
                applied=sum(1 for o in opportunities if o.applied_at is not None),
            )
        )
    totals = {
        "parked": sum(r.parked for r in rows),
        "unknown": sum(r.unknown for r in rows),
        "applied": sum(r.applied for r in rows),
        "stopped": sum(1 for r in rows if r.killed),
    }
    return render(
        request,
        "admin.html",
        {
            "rows": rows,
            "totals": totals,
            "health": await deps.health.check(None),
            "global_killed": await deps.policy.kill_switch.is_engaged(GLOBAL_PROBE_MEMBER),
            "roles": list(MemberRole),
            "version": snoozehire.__version__,
        },
        principal=principal,
    )


@router.post("/admin/members")
async def save_member(request: Request, principal: AdminUser) -> Response:
    """Add a member or update one's name, role and Tailscale login."""
    deps = get_console(request).deps
    form = await request.form()
    member_id = form_str(form, "id", limit=128)
    existing = await deps.members.get(member_id) if member_id else None
    try:
        member = MemberInfo(
            id=member_id,
            display_name=form_str(form, "display_name", limit=100),
            role=MemberRole(form_str(form, "role") or MemberRole.MEMBER.value),
            active=existing.active if existing else True,
            tailscale_login=form_str(form, "tailscale_login", limit=320) or None,
        )
    except (ValidationError, ValueError):
        flash(request, "Check the member ID (letters, digits, . _ : @ -) and the name.", "error")
        return see_other("/admin")
    if member.id == principal.member_id and member.role is not MemberRole.ADMIN:
        flash(request, "You cannot remove your own admin role.", "error")
        return see_other("/admin")
    try:
        await deps.members.save(member)
    except ValueError as exc:
        flash(request, str(exc), "error")
        return see_other("/admin")
    await audit(
        request,
        principal,
        "console.admin.member_saved",
        target=member.id,
        member_id=member.id,
        details={"role": member.role.value, "created": existing is None},
    )
    flash(request, f"Saved member {member.id}.", "ok")
    return see_other("/admin")


@router.post("/admin/members/{member_id}/active")
async def set_active(request: Request, principal: AdminUser, member_id: str) -> Response:
    """Activate or deactivate a member (a deactivated member cannot sign in)."""
    deps = get_console(request).deps
    member = await deps.members.get(member_id[:128])
    if member is None:
        raise HTTPException(status_code=404)
    active = form_bool(await request.form(), "active")
    if member.id == principal.member_id and not active:
        flash(request, "You cannot deactivate yourself.", "error")
        return see_other("/admin")
    await deps.members.save(member.model_copy(update={"active": active}))
    await audit(
        request,
        principal,
        "console.admin.member_active",
        target=member.id,
        member_id=member.id,
        details={"active": active},
    )
    flash(request, f"{member.id} is now {'active' if active else 'deactivated'}.", "ok")
    return see_other("/admin")


@router.post("/admin/kill-switch")
async def global_kill_switch(request: Request, principal: AdminUser) -> Response:
    """Engage or release the global kill switch: every member's modules stop (H7)."""
    deps = get_console(request).deps
    form = await request.form()
    action = form_str(form, "action")
    if action == "engage":
        reason = form_str(form, "reason", limit=300) or "global kill switch in the console"
        await deps.policy.kill_switch.engage(member_id=None, reason=reason, actor=principal.actor)
        await audit(
            request,
            principal,
            "console.admin.kill_switch.engage",
            target="global",
            reason=reason,
            global_action=True,
        )
        flash(request, "Global kill switch engaged. Every member's modules stopped.", "ok")
    elif action == "release":
        await deps.policy.kill_switch.release(member_id=None, actor=principal.actor)
        await audit(
            request,
            principal,
            "console.admin.kill_switch.release",
            target="global",
            global_action=True,
        )
        flash(request, "Global kill switch released.", "ok")
    else:
        raise HTTPException(status_code=400, detail="unknown action")
    return see_other("/admin")
