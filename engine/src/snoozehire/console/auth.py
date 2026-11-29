"""Who is asking, and are they allowed to (TM5, TM6, SEC4, ADR-0007 control 6).

* **Laptop mode:** the session cookie must name the laptop member; it is created only by
  exchanging the per-install token (see :mod:`.routes.auth`).
* **Server mode:** the ``Tailscale-User-Login`` header names the member, but only when
  the request's TCP peer is a trusted proxy (``tailscale serve`` on loopback). Anyone
  who reaches the port directly cannot forge an identity. Funnel traffic is refused on
  every console route (only the webhook app is public).
* **CSRF:** every non-GET request must carry the session's token in the
  ``X-CSRF-Token`` header (HTMX, via ``hx-headers``) or the ``csrf_token`` form field,
  and a cross-site ``Origin`` is refused. The session cookie is ``SameSite=Strict``.
* Every route scopes data by the principal's member ID, never by an ID from the URL or
  the form (TM2, TM9).
"""

from __future__ import annotations

import hmac
import secrets
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, Request

from snoozehire.contracts.config import MemberInfo, MemberRole, RunMode

from .context import get_console
from .reserved import is_reserved

__all__ = [
    "CSRF_FIELD",
    "CSRF_HEADER",
    "SESSION_CSRF",
    "SESSION_MEMBER",
    "AdminUser",
    "AuthError",
    "CsrfError",
    "CurrentUser",
    "Forbidden",
    "NotAuthenticated",
    "Principal",
    "current_principal",
    "ensure_csrf",
    "require_admin",
    "start_session",
    "verify_csrf",
]

SESSION_MEMBER = "member_id"
SESSION_CSRF = "csrf"
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "x-csrf-token"
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_FORM_TYPES = ("application/x-www-form-urlencoded", "multipart/form-data")


class AuthError(Exception):
    """An authentication or authorisation failure, rendered by the app's handler."""

    status_code = 401

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class NotAuthenticated(AuthError):
    """No valid session or identity."""

    status_code = 401


class Forbidden(AuthError):
    """Authenticated (or not) but not allowed."""

    status_code = 403


class CsrfError(Forbidden):
    """Missing or wrong CSRF token, or a cross-site origin."""


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated person behind a request."""

    member: MemberInfo
    via: str

    @property
    def member_id(self) -> str:
        """The member whose data every query is scoped to (TM2)."""
        return self.member.id

    @property
    def is_admin(self) -> bool:
        """True for admins (TM6)."""
        return self.member.role is MemberRole.ADMIN

    @property
    def actor(self) -> str:
        """The audit actor: ``admin:<id>`` or ``member:<id>`` (SEC4)."""
        return f"{'admin' if self.is_admin else 'member'}:{self.member.id}"


def ensure_csrf(request: Request) -> str:
    """Return the session's CSRF token, creating one if needed."""
    token = request.session.get(SESSION_CSRF)
    if not isinstance(token, str) or not token:
        token = secrets.token_urlsafe(32)
        request.session[SESSION_CSRF] = token
    return token


def start_session(request: Request, member_id: str) -> None:
    """Start a fresh session for ``member_id`` with a new CSRF token (no fixation)."""
    request.session.clear()
    request.session[SESSION_MEMBER] = member_id
    request.session[SESSION_CSRF] = secrets.token_urlsafe(32)


async def current_principal(request: Request) -> Principal:
    """FastAPI dependency: the authenticated :class:`Principal` or an :class:`AuthError`."""
    console = get_console(request)
    if console.settings.mode is RunMode.LAPTOP:
        principal = await _laptop_principal(request)
    else:
        principal = await _tailscale_principal(request)
    if is_reserved(principal.member_id):
        msg = "this member ID is reserved by SnoozeHire"
        raise Forbidden(msg)
    request.state.principal = principal
    return principal


async def _laptop_principal(request: Request) -> Principal:
    console = get_console(request)
    settings = console.settings
    if request.session.get(SESSION_MEMBER) != settings.laptop_member_id:
        msg = "sign in with your SnoozeHire console token"
        raise NotAuthenticated(msg)
    member = await console.deps.members.get(settings.laptop_member_id)
    if member is None:
        member = MemberInfo(
            id=settings.laptop_member_id,
            display_name=settings.laptop_display_name,
            role=MemberRole.ADMIN,
        )
    if not member.active:
        msg = "this member is deactivated"
        raise Forbidden(msg)
    return Principal(member=member, via="laptop_token")


async def _tailscale_principal(request: Request) -> Principal:
    console = get_console(request)
    settings = console.settings
    peer = request.client.host if request.client is not None else ""
    if peer not in settings.trusted_proxies:
        msg = "the console is only reachable through tailscale serve"
        raise Forbidden(msg)
    if request.headers.get("tailscale-funnel-request"):
        msg = "the console is not available over Funnel"
        raise Forbidden(msg)
    login = request.headers.get(settings.identity_header, "").strip()
    if not login:
        msg = "no Tailscale identity on the request"
        raise NotAuthenticated(msg)
    member = await console.deps.members.by_login(login)
    if member is None or not member.active:
        msg = "this Tailscale identity is not an active SnoozeHire member"
        raise Forbidden(msg)
    if request.session.get(SESSION_MEMBER) != member.id:
        start_session(request, member.id)
    return Principal(member=member, via="tailscale")


async def require_admin(
    principal: Annotated[Principal, Depends(current_principal)],
) -> Principal:
    """FastAPI dependency: the principal, who must be an admin (TM6)."""
    if not principal.is_admin:
        msg = "admins only"
        raise Forbidden(msg)
    return principal


async def verify_csrf(request: Request) -> None:
    """FastAPI dependency for every state-changing route (SEC4)."""
    if request.method in _SAFE_METHODS:
        return
    origin = request.headers.get("origin")
    if origin is not None and not _same_origin(origin, request):
        msg = "cross-site request refused"
        raise CsrfError(msg)
    expected = request.session.get(SESSION_CSRF)
    supplied = request.headers.get(CSRF_HEADER)
    if not supplied and request.headers.get("content-type", "").startswith(_FORM_TYPES):
        value = (await request.form()).get(CSRF_FIELD)
        supplied = value if isinstance(value, str) else None
    if not isinstance(expected, str) or not expected or not supplied:
        msg = "missing CSRF token; reload the page and try again"
        raise CsrfError(msg)
    if not hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8")):
        msg = "invalid CSRF token; reload the page and try again"
        raise CsrfError(msg)


def _same_origin(origin: str, request: Request) -> bool:
    if origin == "null":
        return False
    host = request.headers.get("host", "")
    return urlsplit(origin).netloc.lower() == host.lower()


CurrentUser = Annotated[Principal, Depends(current_principal)]
"""Route parameter type for any signed-in member."""

AdminUser = Annotated[Principal, Depends(require_admin)]
"""Route parameter type for admins only."""
