"""Build the console ASGI app (TM5, SEC4, ADR-0007, ADR-0008).

``create_app(deps, settings)`` wires the routers, the session cookie, the CSRF checks,
host pinning and the security headers. Pages are server-rendered Jinja2 with HTMX as an
enhancement: every form also works as a plain POST and redirect.

The console never serves the WhatsApp webhook, in any mode, even when ``deps`` carries
one (ADR-0008): ``console serve --server`` runs
:func:`~snoozehire.notify.whatsapp_webhook.create_webhook_app` as its own app on its own
port, the only one Tailscale Funnel points at. Public traffic therefore never reaches
this app, and the separation does not depend on identity or Funnel headers.
"""

from __future__ import annotations

import mimetypes
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from snoozehire.contracts.config import RunMode

from .auth import AuthError, NotAuthenticated
from .context import ConsoleContext, ConsoleDeps
from .ratelimit import SlidingWindowLimiter
from .routes import admin, attention, controls, live, outreach, proposals, setup, sheet
from .routes import auth as auth_routes
from .routes import settings as settings_routes
from .settings import ConsoleSettings
from .web import is_htmx, render, see_other

__all__ = ["SESSION_COOKIE", "create_app"]

SESSION_COOKIE = "snoozehire_session"

_HERE = Path(__file__).parent
_TEMPLATES = _HERE / "templates"
_STATIC = _HERE / "static"

# The live view's module scripts and 3D models: some systems' type tables serve .js as
# text/plain, which browsers refuse to run as a module.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("model/gltf+json", ".gltf")
mimetypes.add_type("model/gltf-binary", ".glb")


def _templates() -> Jinja2Templates:
    env = Environment(
        loader=FileSystemLoader(_TEMPLATES),
        autoescape=select_autoescape(default=True, default_for_string=True),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    return Jinja2Templates(env=env)


def _csp(settings: ConsoleSettings) -> str:
    frame = settings.frame_origin()
    return "; ".join(
        [
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self'",
            "img-src 'self' data:",
            f"frame-src {frame}" if frame else "frame-src 'none'",
            "frame-ancestors 'none'",
            "form-action 'self'",
            "base-uri 'none'",
            "object-src 'none'",
        ]
    )


def create_app(deps: ConsoleDeps, settings: ConsoleSettings) -> FastAPI:
    """Create the console app for ``deps`` and ``settings``."""
    lifespan = deps.lifespan

    def _lifespan(app: FastAPI) -> AbstractAsyncContextManager[None]:
        del app
        assert lifespan is not None  # noqa: S101 - only installed when set
        return lifespan()

    app = FastAPI(
        title="SnoozeHire console",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan if lifespan is not None else None,
    )
    app.state.console = ConsoleContext(
        deps=deps,
        settings=settings,
        templates=_templates(),
        login_limiter=SlidingWindowLimiter(
            settings.login_max_attempts, settings.login_window_seconds
        ),
        htmx=(_STATIC / "htmx.min.js").is_file(),
    )
    app.mount("/static", StaticFiles(directory=_STATIC), name="static")
    for router in (
        auth_routes.router,
        sheet.router,
        attention.router,
        outreach.router,
        proposals.router,
        controls.router,
        live.router,
        setup.router,
        settings_routes.router,
        admin.router,
    ):
        app.include_router(router)
    # deps.whatsapp_webhook is deliberately not mounted here (see the module docstring).

    csp = _csp(settings)
    body_limit = settings.max_upload_bytes + 256 * 1024

    @app.middleware("http")
    async def _security_headers(  # pyright: ignore[reportUnusedFunction]
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > body_limit:
            response: Response = HTMLResponse("Request too large.", status_code=413)
        else:
            response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", csp)
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        # Not "no-referrer": under it browsers send "Origin: null" on every form post,
        # which the CSRF origin check must refuse. "same-origin" still sends nothing to
        # other sites (job links, the noVNC frame), and the console's own posts carry
        # their real origin.
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        if not request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-store")
        if settings.cookies_secure:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret.get_secret_value(),
        session_cookie=SESSION_COOKIE,
        max_age=settings.session_max_age_seconds,
        same_site="strict",
        https_only=settings.cookies_secure,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.hosts))

    @app.exception_handler(AuthError)
    async def _auth_error(  # pyright: ignore[reportUnusedFunction]
        request: Request, exc: AuthError
    ) -> Response:
        laptop = settings.mode is RunMode.LAPTOP
        if isinstance(exc, NotAuthenticated) and laptop:
            target = f"/login?next={request.url.path}"
            if is_htmx(request):
                return Response(status_code=401, headers={"HX-Redirect": target})
            if request.method == "GET":
                return RedirectResponse(target, status_code=303)
        return render(
            request,
            "error.html",
            {"title": "Not allowed", "message": exc.message},
            status_code=exc.status_code,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(  # pyright: ignore[reportUnusedFunction]
        request: Request, exc: StarletteHTTPException
    ) -> Response:
        if exc.status_code == 404:
            title, message = "Not found", "That page or record does not exist."
        else:
            title, message = "Request failed", str(exc.detail)
        if is_htmx(request):
            return HTMLResponse(f"<p class='error'>{title}</p>", status_code=exc.status_code)
        return render(
            request, "error.html", {"title": title, "message": message}, status_code=exc.status_code
        )

    @app.get("/", include_in_schema=False)
    async def _home() -> Response:  # pyright: ignore[reportUnusedFunction]
        return see_other("/sheet")

    return app
