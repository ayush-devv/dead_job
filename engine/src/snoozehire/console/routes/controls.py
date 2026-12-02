"""Run controls: run now, pause, resume and the kill switch (H7, H8).

Everything goes through the policy layer (BUILD_BRIEF rule 3): pauses and the kill
switch are ``PolicyService`` calls, and "run now" is refused here while the kill switch
is engaged or the module is paused (the spine checks again before anything runs).
A member controls only their own switch; the global switch is on the admin page.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from snoozehire.contracts.connectors import Notification, NotificationKind, Priority
from snoozehire.contracts.policy import ModuleName, PauseReason

from ..audit import audit
from ..auth import CurrentUser, Principal, verify_csrf
from ..context import get_console
from ..ports import RunRefused
from ..web import action_reply, flash, form_str, render, see_other, wants_json

__all__ = ["notify_member", "router"]

router = APIRouter(dependencies=[Depends(verify_csrf)])

_ACTIONS = frozenset({"run-now", "pause", "resume", "kill", "release"})


def _module(raw: str) -> ModuleName | None:
    if not raw or raw == "all":
        return None
    try:
        return ModuleName(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="unknown module") from None


async def notify_member(
    request: Request, member_id: str, kind: NotificationKind, title: str, body: str = ""
) -> None:
    """Send a safety alert through the dispatcher, if notifications are wired and the
    policy service does not already send it (E6, H7)."""
    deps = get_console(request).deps
    dispatcher = deps.dispatcher
    if dispatcher is None or deps.policy_notifies:
        return
    await dispatcher.notify(
        Notification(member_id=member_id, kind=kind, priority=Priority.HIGH, title=title, body=body)
    )


@router.get("/controls")
async def controls_page(request: Request, principal: CurrentUser) -> Response:
    """Current switch and pause state of the member's modules."""
    deps = get_console(request).deps
    policy = deps.policy
    member = principal.member_id
    modules: list[dict[str, str]] = []
    for module in ModuleName:
        reason = await policy.paused_reason(member, module)
        modules.append({"name": module.value, "paused": reason.value if reason else ""})
    # H5/T4: what recent runs applied to, skipped and parked by reason, and their tokens.
    runs = await deps.runs.recent_runs(member, limit=10) if deps.runs is not None else None
    return render(
        request,
        "controls.html",
        {
            "killed": await policy.kill_switch.is_engaged(member),
            "modules": modules,
            "runs": runs,
        },
        principal=principal,
    )


@router.post("/controls/{action}")
async def control(request: Request, principal: CurrentUser, action: str) -> Response:
    """Run one control action for the signed-in member."""
    if action not in _ACTIONS:
        raise HTTPException(status_code=404)
    form = await request.form()
    module = _module(form_str(form, "module"))
    message, ok = await _run(
        request, principal, action, module, form_str(form, "reason", limit=300)
    )
    if wants_json(request):  # the live view's Claude card
        return action_reply(message, ok=ok)
    flash(request, message, "ok" if ok else "error")
    return see_other("/controls")


async def _run(
    request: Request, principal: Principal, action: str, module: ModuleName | None, reason: str
) -> tuple[str, bool]:
    deps = get_console(request).deps
    policy = deps.policy
    member = principal.member_id
    scope = module.value if module else "all"
    if action == "run-now":
        if await policy.kill_switch.is_engaged(member):
            await audit(
                request,
                principal,
                "console.run_now",
                target=scope,
                outcome="refused",
                reason="kill_switch",
            )
            return "The kill switch is on; nothing can run until you release it.", False
        if module is not None and (paused := await policy.paused_reason(member, module)):
            await audit(
                request,
                principal,
                "console.run_now",
                target=scope,
                outcome="refused",
                reason=f"paused:{paused.value}",
            )
            return f"{module.value} is paused ({paused.value}); resume it first.", False
        try:
            run_id = await deps.runner.run_now(member, module)
        except RunRefused as exc:
            await audit(
                request,
                principal,
                "console.run_now",
                target=scope,
                outcome="refused",
                reason=exc.message[:300],
            )
            return f"Nothing started: {exc.message}", False
        await audit(request, principal, "console.run_now", target=scope, details={"run_id": run_id})
        return f"Started a run of {scope} ({run_id}).", True
    if action == "pause":
        await policy.pause(member, module, PauseReason.MANUAL, reason or "paused in the console")
        await audit(request, principal, "console.pause", target=scope, reason=reason)
        await notify_member(request, member, NotificationKind.PAUSED, f"Paused: {scope}", reason)
        return f"Paused {scope}.", True
    if action == "resume":
        await policy.resume(member, module)
        await audit(request, principal, "console.resume", target=scope)
        return f"Resumed {scope}.", True
    if action == "kill":
        await policy.kill_switch.engage(
            member_id=member, reason=reason or "kill switch in the console", actor=principal.actor
        )
        await audit(request, principal, "console.kill_switch.engage", target=member, reason=reason)
        await notify_member(
            request,
            member,
            NotificationKind.KILL_SWITCH,
            "Kill switch engaged",
            "Everything stopped. Release it in the console to continue.",
        )
        return "Kill switch engaged. Every module stopped.", True
    await policy.kill_switch.release(member_id=member, actor=principal.actor)
    await audit(request, principal, "console.kill_switch.release", target=member)
    if await policy.kill_switch.is_engaged(member):
        return "Your switch is released, but the admin's global kill switch is still on.", False
    return "Kill switch released.", True
