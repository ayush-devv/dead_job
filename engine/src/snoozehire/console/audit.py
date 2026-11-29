"""Audit every member and admin action taken in the console (SEC4, PR-6, H5).

Details never carry secret values: callers pass only names and IDs, and any key that
looks like a credential is dropped here as a second line of defence (SEC1).
"""

from __future__ import annotations

from collections.abc import Mapping

from fastapi import Request
from pydantic import JsonValue

from snoozehire.contracts.policy import AuditEvent

from .auth import Principal
from .context import get_console

__all__ = ["audit", "scrub"]

_SENSITIVE = ("password", "token", "secret", "otp", "credential")


def scrub(details: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """Drop keys that look like they could hold a credential."""
    return {k: v for k, v in details.items() if not any(s in k.lower() for s in _SENSITIVE)}


async def audit(
    request: Request,
    principal: Principal | None,
    action: str,
    *,
    target: str = "",
    outcome: str = "ok",
    reason: str = "",
    details: Mapping[str, JsonValue] | None = None,
    member_id: str | None = None,
    global_action: bool = False,
) -> None:
    """Record one console action. ``member_id`` defaults to the principal's member;
    ``global_action`` records a server-wide admin action with no member."""
    console = get_console(request)
    client = request.client.host if request.client is not None else ""
    payload: dict[str, JsonValue] = {"client": client, **scrub(details or {})}
    scope = member_id if member_id is not None else (principal.member_id if principal else None)
    await console.deps.audit.record(
        AuditEvent(
            member_id=None if global_action else scope,
            actor=principal.actor if principal else "anonymous",
            action=action,
            target=target,
            outcome=outcome,
            reason=reason,
            details=payload,
        )
    )
