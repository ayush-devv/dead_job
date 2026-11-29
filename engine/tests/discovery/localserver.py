"""A tiny loopback HTTP server and fixture fetcher for discovery tests (no real network).

``LocalServer`` serves canned responses on 127.0.0.1 from a background thread, so the
sources' real httpx code paths run end to end without leaving the machine.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from snoozehire.discovery.fetch import FetchedPage, FetchError


@dataclass(frozen=True, slots=True)
class Canned:
    """One canned response."""

    body: str
    status: int = 200
    content_type: str = "application/json"


type Route = Callable[[str, Mapping[str, list[str]]], Canned | None]


@dataclass
class LocalServer:
    """Routes: ``path -> Canned`` or callables ``(path, query) -> Canned | None``."""

    routes: dict[str, Canned] = field(default_factory=dict[str, Canned])
    handlers: list[Route] = field(default_factory=list[Route])
    requests: list[str] = field(default_factory=list[str])
    base_url: str = ""

    def respond(self, target: str) -> Canned:
        parts = urlsplit(target)
        self.requests.append(target)
        if parts.path in self.routes:
            return self.routes[parts.path]
        query = parse_qs(parts.query)
        for handler in self.handlers:
            found = handler(parts.path, query)
            if found is not None:
                return found
        return Canned('{"error": "not found"}', status=404)


@contextmanager
def serve(server: LocalServer) -> Generator[LocalServer]:
    """Run ``server`` on 127.0.0.1 for the duration of the ``with`` block."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            canned = server.respond(self.path)
            payload = canned.body.encode("utf-8")
            self.send_response(canned.status)
            self.send_header("Content-Type", canned.content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    server.base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield server
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@dataclass
class FixtureFetcher:
    """A :class:`~snoozehire.discovery.fetch.PageFetcher` answering from a function."""

    answer: Callable[[str], FetchedPage | None]
    calls: list[str] = field(default_factory=list[str])

    async def fetch(self, url: str) -> FetchedPage:
        self.calls.append(url)
        page = self.answer(url)
        if page is None:
            msg = f"no fixture for {url}"
            raise FetchError(msg)
        return page
