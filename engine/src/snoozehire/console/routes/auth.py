"""Sign-in and sign-out (TM5, SEC4).

Laptop mode exchanges the per-install token for a session cookie, rate-limited per
client. ``GET /auth?token=...`` is what ``snoozehire console open`` opens in the
browser; it redirects straight away so the token does not stay in the address bar.
Server mode has no sign-in page: Tailscale provides the identity (and the 2FA).
"""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response

from snoozehire.contracts.config import RunMode

from ..audit import audit
from ..auth import CurrentUser, start_session, verify_csrf
from ..context import get_console
from ..web import form_str, render, safe_next, see_other

__all__ = ["router"]

router = APIRouter(dependencies=[Depends(verify_csrf)])


@router.get("/healthz", include_in_schema=False)
async def healthz() -> Response:
    """Liveness probe for containers; reveals nothing."""
    return JSONResponse({"ok": True})


@router.get("/login")
async def login_page(
    request: Request, next_url: Annotated[str | None, Query(alias="next")] = None
) -> Response:
    """The token sign-in form (laptop mode)."""
    if get_console(request).settings.mode is RunMode.SERVER:
        return render(
            request,
            "error.html",
            {
                "title": "Signed in by Tailscale",
                "message": "Open the console through your tailnet address; Tailscale "
                "identifies you, no password needed.",
            },
        )
    return render(request, "login.html", {"next": safe_next(next_url), "error": None})


@router.post("/login")
async def login(request: Request) -> Response:
    """Exchange the console token for a session."""
    form = await request.form()
    return await _exchange(
        request, form_str(form, "token", limit=512), safe_next(form_str(form, "next"))
    )


@router.get("/auth")
async def token_link(request: Request, token: str = "") -> Response:
    """One-click sign-in link used by ``snoozehire console open``."""
    return await _exchange(request, token[:512], "/")


async def _exchange(request: Request, token: str, target: str) -> Response:
    console = get_console(request)
    settings = console.settings
    if settings.mode is not RunMode.LAPTOP or settings.laptop_token is None:
        return render(
            request,
            "error.html",
            {"title": "Not available", "message": "Token sign-in is for laptop mode."},
            status_code=404,
        )
    client = request.client.host if request.client is not None else "unknown"
    member_id = settings.laptop_member_id
    if not console.login_limiter.allow(client):
        await audit(request, None, "console.login", outcome="rate_limited", member_id=member_id)
        return render(
            request,
            "login.html",
            {"next": target, "error": "Too many attempts. Wait a few minutes and try again."},
            status_code=429,
        )
    expected = settings.laptop_token.get_secret_value().encode("utf-8")
    if not token or not hmac.compare_digest(token.encode("utf-8"), expected):
        await audit(request, None, "console.login", outcome="refused", member_id=member_id)
        return render(
            request,
            "login.html",
            {"next": target, "error": "That token is not right. Run 'snoozehire console open'."},
            status_code=401,
        )
    console.login_limiter.reset(client)
    start_session(request, member_id)
    await audit(request, None, "console.login", outcome="ok", member_id=member_id)
    return see_other(target)


@router.post("/logout")
async def logout(request: Request, principal: CurrentUser) -> Response:
    """End the session."""
    await audit(request, principal, "console.logout")
    request.session.clear()
    laptop = get_console(request).settings.mode is RunMode.LAPTOP
    return see_other("/login" if laptop else "/sheet")
