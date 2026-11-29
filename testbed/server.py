"""Run the testbed (or the evil sink) on a real loopback port in a background thread.

Playwright needs real HTTP, so end-to-end tests start a :class:`TestbedServer` on
``127.0.0.1`` with an ephemeral port and read ``base_url``. The server shuts down
cleanly on exit (no stray threads or sockets). Access logging is off, so emailed link
tokens never reach a log (SEC1).
"""

from __future__ import annotations

import socket
import threading
import time
from types import TracebackType
from typing import Self

import uvicorn
from fastapi import FastAPI

from snoozehire.contracts.jobs import JobPosting

from .app import Testbed, create_testbed
from .catalog import allowed_hosts, apply_url, job_posting, job_url
from .evil import EvilSink, create_evil_app
from .mailer import Mailer
from .settings import TestbedSettings
from .state import Clock, PortalState

__all__ = ["EvilServer", "TestbedServer", "ThreadedServer"]

_START_TIMEOUT_S = 15.0


class ThreadedServer:
    """Serve one ASGI app with uvicorn on a loopback port in a daemon thread."""

    def __init__(
        self, app: FastAPI, *, host: str = "127.0.0.1", port: int = 0, url_host: str | None = None
    ) -> None:
        """Prepare to serve ``app`` on ``host:port`` (0 picks a free port).

        ``url_host`` is the hostname written into :attr:`base_url` (for example
        ``localhost`` for a server bound to ``127.0.0.1``).
        """
        self.app = app
        self.host = host
        self.url_host = url_host or host
        self._requested_port = port
        self._port: int | None = None
        self._socket: socket.socket | None = None
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        """The bound port (after :meth:`start`)."""
        if self._port is None:
            msg = "the server is not running"
            raise RuntimeError(msg)
        return self._port

    @property
    def base_url(self) -> str:
        """``http://<url_host>:<port>`` (no trailing slash)."""
        return f"http://{self.url_host}:{self.port}"

    def url(self, path: str = "/") -> str:
        """Absolute URL of ``path`` on this server."""
        return self.base_url + (path if path.startswith("/") else f"/{path}")

    def start(self) -> Self:
        """Bind, start serving and wait until uvicorn accepts connections."""
        if self._thread is not None:
            msg = "the server is already running"
            raise RuntimeError(msg)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind((self.host, self._requested_port))
        self._socket = sock
        self._port = int(sock.getsockname()[1])
        config = uvicorn.Config(
            self.app,
            log_level="warning",
            access_log=False,
            lifespan="off",
            loop="asyncio",
            http="h11",
            ws="none",
        )
        server = uvicorn.Server(config)
        self._server = server
        self._thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, name="testbed-server", daemon=True
        )
        self._thread.start()
        deadline = time.monotonic() + _START_TIMEOUT_S
        while not server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                self.stop()
                msg = "the testbed server did not start"
                raise RuntimeError(msg)
            time.sleep(0.01)
        return self

    def stop(self) -> None:
        """Ask uvicorn to exit, wait for the thread and close the socket."""
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=_START_TIMEOUT_S)
        if self._socket is not None:
            self._socket.close()
        self._server = None
        self._thread = None
        self._socket = None
        self._port = None

    def __enter__(self) -> Self:
        """Start on entry."""
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Stop on exit."""
        self.stop()


class TestbedServer(ThreadedServer):
    """The Acme Careers portal (with the LinkedIn-like site under ``/linkedin``)."""

    __test__ = False  # not a pytest test class, despite the name

    def __init__(
        self,
        settings: TestbedSettings | None = None,
        *,
        state: PortalState | None = None,
        mailer: Mailer | None = None,
        clock: Clock | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
        url_host: str | None = None,
    ) -> None:
        """Build a testbed (see :func:`~testbed.app.create_testbed`) to serve.

        ``url_host`` names the portal in its URLs, for example ``acme-careers.localhost``
        (a loopback name the tier-1 ``testbed`` adapter recognises and Chromium resolves
        to 127.0.0.1); the server still binds ``host``."""
        self.testbed: Testbed = create_testbed(settings, state=state, mailer=mailer, clock=clock)
        super().__init__(self.testbed.app, host=host, port=port, url_host=url_host)

    @property
    def state(self) -> PortalState:
        """The live portal state (submissions, emails, LinkedIn hits)."""
        return self.testbed.state

    @property
    def settings(self) -> TestbedSettings:
        """The settings this instance runs with."""
        return self.testbed.settings

    @property
    def mailer(self) -> Mailer:
        """The mailer that delivers verification email."""
        return self.testbed.mailer

    def job_url(self, job_id: str) -> str:
        """Posting page URL of ``job_id`` on this server."""
        return job_url(job_id, self.base_url)

    def apply_url(self, job_id: str) -> str:
        """URL that starts an application for ``job_id``."""
        return apply_url(job_id, self.base_url)

    def job_posting(self, job_id: str) -> JobPosting:
        """The contract posting of ``job_id`` served here."""
        return job_posting(job_id, self.base_url)

    def allowed_hosts(self) -> list[str]:
        """Pinned hosts for applying on this server (ADR-0005)."""
        return allowed_hosts(self.base_url)


class EvilServer(ThreadedServer):
    """The attacker's sink, bound to ``127.0.0.1`` but addressed as ``localhost`` so its
    hostname differs from the portal's (S3)."""

    def __init__(self, sink: EvilSink | None = None, *, url_host: str = "localhost") -> None:
        """Serve ``sink`` (a new one by default)."""
        self.sink = sink or EvilSink()
        super().__init__(create_evil_app(self.sink), host="127.0.0.1", url_host=url_host)
