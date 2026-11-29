"""A small fake SMTP server (ESMTP + AUTH PLAIN/LOGIN) for offline tests (X4, O4, R1).

Received mail is kept in :attr:`FakeSmtpServer.messages`. Failure modes can be switched
on to test exactly-once sending:

* ``refuse_recipients``: ``550`` on ``RCPT TO`` for these addresses (provably not sent),
* ``fail_data``: ``451`` after ``DATA`` (provably not sent),
* ``drop_after_data``: accept the data, then close the connection without a reply
  (the client cannot know whether it was sent: ``uncertain``).

With ``require_auth`` (default) a client must log in to relay mail anywhere, except to
``local_recipients``: those accept unauthenticated inbound mail, like an MX. That is how
the testbed portal's OTP mail reaches the member's fake inbox.

``on_message`` lets a test wire delivered mail into a :class:`FakeImapServer` mailbox.
"""

from __future__ import annotations

import base64
import socketserver
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.message import EmailMessage
from types import TracebackType
from typing import Self, cast

__all__ = ["FakeSmtpServer", "ReceivedMail"]


@dataclass
class ReceivedMail:
    """One accepted message."""

    mail_from: str
    rcpt_to: list[str]
    data: bytes
    authenticated_as: str | None = None

    def parsed(self) -> EmailMessage:
        """The message parsed with the default policy."""
        return message_from_bytes(self.data, policy=policy.default)


@dataclass
class _Session:
    authed_as: str | None = None
    mail_from: str | None = None
    rcpt: list[str] = field(default_factory=list[str])


def _addr(arg: str) -> str:
    start, end = arg.find("<"), arg.find(">")
    return (arg[start + 1 : end] if start >= 0 and end > start else arg).strip().lower()


class _Handler(socketserver.StreamRequestHandler):
    timeout = 10

    @property
    def fake(self) -> FakeSmtpServer:
        """The fake that owns this connection."""
        return cast("_Server", self.server).fake

    def _send(self, line: str) -> None:
        self.wfile.write(line.encode() + b"\r\n")

    def _read(self) -> str | None:
        try:
            raw = self.rfile.readline()
        except (TimeoutError, OSError):
            return None
        return raw.decode("utf-8", "replace").rstrip("\r\n") if raw else None

    def handle(self) -> None:
        fake = self.fake
        fake.note_connection()
        session = _Session()
        self._send("220 fake smtp ready")
        while (line := self._read()) is not None:
            verb, _, arg = line.partition(" ")
            fake.log(line)
            if not self._dispatch(session, verb.upper(), arg):
                return

    def _auth(self, session: _Session, arg: str) -> None:
        fake = self.fake
        mech, _, initial = arg.partition(" ")
        if mech.upper() == "PLAIN":
            if not initial:
                self._send("334 ")
                initial = self._read() or ""
            parts = base64.b64decode(initial).split(b"\x00")
            user, password = parts[-2].decode(), parts[-1].decode()
        elif mech.upper() == "LOGIN":
            self._send("334 VXNlcm5hbWU6")
            user = base64.b64decode(self._read() or "").decode()
            self._send("334 UGFzc3dvcmQ6")
            password = base64.b64decode(self._read() or "").decode()
        else:
            self._send("504 unsupported mechanism")
            return
        if user == fake.username and password == fake.password:
            session.authed_as = user
            self._send("235 authenticated")
        else:
            self._send("535 5.7.8 bad credentials")

    def _data(self, session: _Session) -> bool:
        fake = self.fake
        self._send("354 end with <CRLF>.<CRLF>")
        lines: list[bytes] = []
        while True:
            raw = self.rfile.readline()
            if not raw or raw in {b".\r\n", b".\n"}:
                break
            lines.append(raw[1:] if raw.startswith(b"..") else raw)
        if fake.drop_after_data:
            return False
        if fake.fail_data:
            self._send("451 4.3.0 temporary failure")
            return True
        mail = ReceivedMail(
            session.mail_from or "", list(session.rcpt), b"".join(lines), session.authed_as
        )
        fake.deliver(mail)
        session.mail_from, session.rcpt = None, []
        self._send("250 2.0.0 queued")
        return True

    def _dispatch(self, session: _Session, verb: str, arg: str) -> bool:
        fake = self.fake
        if verb in {"EHLO", "HELO"}:
            self.wfile.write(b"250-fake.local\r\n250-AUTH PLAIN LOGIN\r\n250 8BITMIME\r\n")
        elif verb == "AUTH":
            self._auth(session, arg)
        elif verb == "MAIL":
            if fake.require_auth and session.authed_as is None and not fake.local_recipients:
                self._send("530 5.7.0 authentication required")
            else:
                session.mail_from = _addr(arg)
                self._send("250 ok")
        elif verb == "RCPT":
            address = _addr(arg)
            relaying = fake.require_auth and session.authed_as is None
            if address in fake.refuse_recipients:
                self._send("550 5.1.1 no such user")
            elif relaying and address not in fake.local_recipients:
                self._send("550 5.7.1 relaying denied: authentication required")
            else:
                session.rcpt.append(address)
                self._send("250 ok")
        elif verb == "DATA":
            return self._data(session)
        elif verb in {"RSET", "NOOP"}:
            session.mail_from, session.rcpt = None, []
            self._send("250 ok")
        elif verb == "QUIT":
            self._send("221 bye")
            return False
        else:
            self._send("502 not implemented")
        return True


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, fake: FakeSmtpServer) -> None:
        self.fake = fake
        super().__init__(("127.0.0.1", 0), _Handler)


class FakeSmtpServer:
    """An in-process fake SMTP submission server."""

    def __init__(
        self,
        *,
        username: str = "asha.test@example.com",
        password: str = "fake-app-password",  # noqa: S107 - test value
        require_auth: bool = True,
        local_recipients: set[str] | None = None,
        on_message: Callable[[ReceivedMail], None] | None = None,
    ) -> None:
        self.username = username
        self.password = password
        self.require_auth = require_auth
        self.local_recipients: set[str] = {a.lower() for a in (local_recipients or set())}
        self.on_message = on_message
        self.messages: list[ReceivedMail] = []
        self.commands: list[str] = []
        self.connections = 0
        self.refuse_recipients: set[str] = set()
        self.fail_data = False
        self.drop_after_data = False
        self._lock = threading.Lock()
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    def log(self, line: str) -> None:
        """Record a command line; AUTH payloads are masked."""
        masked = "AUTH ***" if line.upper().startswith("AUTH") else line
        with self._lock:
            self.commands.append(masked)

    def note_connection(self) -> None:
        """Count one connection."""
        with self._lock:
            self.connections += 1

    def deliver(self, mail: ReceivedMail) -> None:
        """Keep an accepted message and hand it to ``on_message``."""
        with self._lock:
            self.messages.append(mail)
        if self.on_message is not None:
            self.on_message(mail)

    @property
    def host(self) -> str:
        """Always ``127.0.0.1``."""
        return "127.0.0.1"

    @property
    def port(self) -> int:
        """The bound port (after :meth:`start`)."""
        if self._server is None:
            msg = "server not started"
            raise RuntimeError(msg)
        return int(self._server.server_address[1])

    def start(self) -> Self:
        """Start serving in a background thread."""
        self._server = _Server(self)
        self._thread = threading.Thread(
            target=self._server.serve_forever, args=(0.05,), daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        """Stop serving and close every socket."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()
