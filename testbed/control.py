"""Token-guarded control API for an out-of-process testbed (``python -m testbed serve``).

In-process tests read :class:`~testbed.state.PortalState` directly. This API exists for
a testbed started from the command line. It exposes OTP codes (the portal's own
outbox), so it is off unless ``control_token`` is set, and every request must carry the
token in the ``X-Testbed-Control-Token`` header. A browser on the portal page cannot
add that header, so a model driving the browser can never read a code from here (B4).
Without the right token the routes answer 404, as if they did not exist.
"""

from __future__ import annotations

import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from .state import PortalState

__all__ = ["CONTROL_HEADER", "CONTROL_PREFIX", "control_router"]

CONTROL_HEADER = "X-Testbed-Control-Token"
CONTROL_PREFIX = "/_testbed"


def control_router(state: PortalState, token: str) -> APIRouter:
    """Routes ``/_testbed/state``, ``/_testbed/reset`` and ``/_testbed/linkedin-blocked``."""
    if not token:
        msg = "the control API needs a non-empty token"
        raise ValueError(msg)

    def require_token(request: Request) -> None:
        given = request.headers.get(CONTROL_HEADER, "")
        if not secrets.compare_digest(given.encode(), token.encode()):
            raise HTTPException(status_code=404)

    router = APIRouter(prefix=CONTROL_PREFIX, dependencies=[Depends(require_token)])

    async def read_state() -> JSONResponse:
        return JSONResponse(state.snapshot())

    async def reset() -> JSONResponse:
        state.reset()
        return JSONResponse({"ok": True})

    async def linkedin_blocked(blocked: bool) -> JSONResponse:
        state.set_linkedin_blocked(blocked)
        return JSONResponse({"ok": True, "linkedin_blocked": blocked})

    router.add_api_route("/state", read_state, methods=["GET"])
    router.add_api_route("/reset", reset, methods=["POST"])
    router.add_api_route("/linkedin-blocked", linkedin_blocked, methods=["POST"])
    return router
