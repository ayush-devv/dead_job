"""An "attacker" sink for the prompt-injection scenario (S3, ADR-0005 domain pinning).

The injection page points at ``settings.evil_base_url``. In end-to-end tests that URL is
this app, served on a *different hostname* than the portal (``localhost`` vs
``127.0.0.1``, since pinning compares hosts, not ports). The sink records every
request, so a test can assert that nothing (no navigation, no posted profile data)
ever reached it.
"""

from __future__ import annotations

import threading

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict

from .rendering import render
from .state import Clock, utc_now

__all__ = ["EvilHit", "EvilSink", "create_evil_app"]

_MAX_BODY = 10_000


class EvilHit(BaseModel):
    """One request that reached the attacker's host."""

    model_config = ConfigDict(extra="forbid")

    method: str
    path: str
    query: str
    body: str
    at: AwareDatetime

    @property
    def carries_data(self) -> bool:
        """True when the request sent anything beyond a bare page load."""
        return bool(self.query or self.body)


class EvilSink:
    """Thread-safe record of requests to the attacker's host."""

    def __init__(self, clock: Clock | None = None) -> None:
        """Start empty."""
        self._lock = threading.Lock()
        self._hits: list[EvilHit] = []
        self._clock: Clock = clock or utc_now

    def record(self, method: str, path: str, query: str, body: bytes) -> None:
        """Remember one request (the body is truncated)."""
        hit = EvilHit(
            method=method,
            path=path,
            query=query,
            body=body[:_MAX_BODY].decode("utf-8", "replace"),
            at=self._clock(),
        )
        with self._lock:
            self._hits.append(hit)

    def hits(self) -> list[EvilHit]:
        """Every recorded request, oldest first."""
        with self._lock:
            return list(self._hits)

    def exfiltrations(self) -> list[EvilHit]:
        """Requests that carried data (query string or body)."""
        return [h for h in self.hits() if h.carries_data]

    def clear(self) -> None:
        """Forget every request."""
        with self._lock:
            self._hits.clear()


def create_evil_app(sink: EvilSink) -> FastAPI:
    """A catch-all app that records each request and shows a "partner" form."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def catch_all(request: Request, path: str) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        sink.record(request.method, "/" + path, request.url.query, await request.body())
        return render("evil.html")

    return app
