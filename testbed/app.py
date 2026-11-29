"""Assemble the testbed: portal routes, optional control API, the LinkedIn-like mount."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .control import control_router
from .linkedin import create_linkedin_app
from .mailer import Mailer, MemoryMailer, SmtpMailer
from .portal import Portal
from .settings import TestbedSettings
from .state import Clock, PortalState

__all__ = ["Testbed", "create_app", "create_testbed"]


@dataclass(frozen=True, slots=True)
class Testbed:
    """One testbed instance: the ASGI app plus the state and mailer behind it."""

    __test__ = False  # not a pytest test class, despite the name

    settings: TestbedSettings
    state: PortalState
    mailer: Mailer
    app: FastAPI


def _default_mailer(settings: TestbedSettings) -> Mailer:
    if settings.smtp_host:
        return SmtpMailer(settings.smtp_host, settings.smtp_port, timeout_s=settings.smtp_timeout_s)
    return MemoryMailer()


def create_testbed(
    settings: TestbedSettings | None = None,
    *,
    state: PortalState | None = None,
    mailer: Mailer | None = None,
    clock: Clock | None = None,
) -> Testbed:
    """Build a testbed. Defaults: in-memory mail, fresh state, control API off."""
    settings = settings or TestbedSettings()
    state = state or PortalState(seed=settings.seed, clock=clock)
    mailer = mailer or _default_mailer(settings)
    app = FastAPI(title="Acme Careers Testbed", docs_url=None, redoc_url=None, openapi_url=None)
    portal = Portal(settings, state, mailer)
    app.include_router(portal.router())
    if settings.control_token:
        app.include_router(control_router(state, settings.control_token))
    if settings.mount_linkedin:
        app.mount("/linkedin", create_linkedin_app(settings, state))

    async def html_404(request: Request, exc: Exception) -> HTMLResponse:
        del request
        if isinstance(exc, StarletteHTTPException) and exc.status_code != 404:
            return HTMLResponse(str(exc.detail), status_code=exc.status_code)
        return portal.not_found()

    app.add_exception_handler(StarletteHTTPException, html_404)
    return Testbed(settings=settings, state=state, mailer=mailer, app=app)


def create_app(settings: TestbedSettings | None = None) -> FastAPI:
    """Just the ASGI app (for ``uvicorn testbed.app:create_app --factory``)."""
    return create_testbed(settings).app
