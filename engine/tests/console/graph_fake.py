"""A local fake of the WhatsApp Cloud API ``/messages`` endpoint (no network).

Served in-process through ``httpx.ASGITransport`` or on a real localhost port with
:func:`serve_on_localhost`, like the testbed portal.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import cast

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

__all__ = ["ACCESS_TOKEN", "FAILING_NUMBER", "GraphFake", "serve_on_localhost"]

ACCESS_TOKEN = "graph-access-token-for-tests"
FAILING_NUMBER = "15550100666"
"""Sends to this number fail with a Meta error (code 131026: message undeliverable)."""


class GraphFake:
    """Records every request; checks the bearer token like the real API."""

    def __init__(self) -> None:
        self.requests: list[dict[str, object]] = []
        self.auth_headers: list[str] = []
        self.app = FastAPI()
        self._ids = 0
        self.app.add_api_route(
            "/{version}/{phone_number_id}/messages", self._messages, methods=["POST"]
        )

    async def _messages(self, version: str, phone_number_id: str, request: Request) -> Response:
        auth = request.headers.get("authorization", "")
        self.auth_headers.append(auth)
        if auth != f"Bearer {ACCESS_TOKEN}":
            return JSONResponse({"error": {"code": 190, "message": "bad token"}}, status_code=401)
        body = cast("dict[str, object]", await request.json())
        self.requests.append({"version": version, "phone_number_id": phone_number_id, **body})
        if body.get("to") == FAILING_NUMBER:
            return JSONResponse({"error": {"code": 131026, "message": "undeliverable"}}, 400)
        self._ids += 1
        return JSONResponse(
            {
                "messaging_product": "whatsapp",
                "contacts": [{"input": body.get("to"), "wa_id": body.get("to")}],
                "messages": [{"id": f"wamid.TEST.{self._ids}"}],
            }
        )


@contextmanager
def serve_on_localhost(app: FastAPI) -> Generator[str]:
    """Run ``app`` with uvicorn on a free 127.0.0.1 port; yields the base URL."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
