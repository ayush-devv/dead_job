"""Test doubles for the outreach module: a scripted mail connector, a controllable clock,
a recording sleeper and notifier, and a local fake Reacher server (no network)."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast

from pydantic import JsonValue

from snoozehire.contracts.connectors import (
    ConnectorHealth,
    MailFilter,
    MailMessage,
    Notification,
    NotifyResult,
    OtpRequest,
    OtpResult,
    OutgoingEmail,
    SendResult,
)
from snoozehire.contracts.resume import ContactInfo, FactBank
from snoozehire.contracts.tools import SendStatus

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "outreach"

T0 = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
"""A fixed Monday morning used as "now" in most tests."""


def fixture_text(name: str) -> str:
    """Read one fixture file from engine/tests/fixtures/outreach."""
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeClock:
    """A settable clock: ``clock()`` returns :attr:`now`."""

    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> datetime:
        """Move forward by ``timedelta(**kwargs)`` and return the new time."""
        self.now = self.now + timedelta(**kwargs)
        return self.now


class RecordingSleeper:
    """An async sleeper that records requested waits and advances an optional clock."""

    def __init__(self, clock: FakeClock | None = None) -> None:
        self.waits: list[float] = []
        self._clock = clock

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)
        if self._clock is not None:
            self._clock.advance(seconds=seconds)


type SendAction = SendStatus | type[Exception] | Callable[[OutgoingEmail], SendResult]


class FakeMailConnector:
    """A :class:`~snoozehire.contracts.connectors.MailConnector` that records sends.

    ``script`` gives the outcome of each successive ``send`` call: a :class:`SendStatus`,
    an exception class to raise, or a callable. Without a script every send succeeds.
    Like the real connector it reports ``duplicate`` for a Message-ID it already sent.
    """

    def __init__(
        self,
        *,
        script: Sequence[SendAction] = (),
        inbox: Sequence[MailMessage] = (),
        clock: FakeClock | None = None,
    ) -> None:
        self._script: list[SendAction] = list(script)
        self.attempts: list[OutgoingEmail] = []
        self.delivered: list[OutgoingEmail] = []
        self.inbox: list[MailMessage] = list(inbox)
        self.filters: list[MailFilter] = []
        self._clock = clock or FakeClock()

    @property
    def name(self) -> str:
        return "fake_mail"

    def deliver(self, message: OutgoingEmail) -> SendResult:
        """Record ``message`` as delivered (or duplicate) and return the result."""
        if any(m.message_id == message.message_id for m in self.delivered):
            return SendResult(status=SendStatus.DUPLICATE, message_id=message.message_id)
        self.delivered.append(message)
        return SendResult(
            status=SendStatus.SENT, message_id=message.message_id, sent_at=self._clock()
        )

    async def send(self, message: OutgoingEmail) -> SendResult:
        self.attempts.append(message)
        action: SendAction = self._script.pop(0) if self._script else SendStatus.SENT
        if isinstance(action, SendStatus):
            if action is SendStatus.SENT:
                return self.deliver(message)
            return SendResult(status=action, message_id=message.message_id, detail="scripted")
        if isinstance(action, type):
            raise action("scripted connector failure")
        return action(message)

    async def fetch_otp(self, request: OtpRequest) -> OtpResult:
        del request
        return OtpResult(found=False, reads_used=0)

    async def fetch_job_mail(self, mail_filter: MailFilter) -> list[MailMessage]:
        self.filters.append(mail_filter)
        return [m for m in self.inbox if m.received_at >= mail_filter.since]

    async def health(self) -> ConnectorHealth:
        return ConnectorHealth(name=self.name, ok=True)


class RecordingNotifier:
    """A :class:`~snoozehire.contracts.connectors.Notifier` that keeps notifications."""

    def __init__(self) -> None:
        self.sent: list[Notification] = []

    @property
    def name(self) -> str:
        return "recording"

    async def notify(self, notification: Notification) -> NotifyResult:
        self.sent.append(notification)
        return NotifyResult(channel=self.name, delivered=True)


# --------------------------------------------------------------------------- fake Reacher


type ReacherReply = Mapping[str, JsonValue] | int
"""A JSON verdict body, or an HTTP status code to answer with instead."""


class FakeReacher:
    """Verdicts for a local fake Reacher (``POST /v0/check_email``)."""

    def __init__(
        self,
        *,
        mailboxes: Mapping[str, str] | None = None,
        catch_all_domains: Sequence[str] = (),
        no_mx_domains: Sequence[str] = (),
        unknown_domains: Sequence[str] = (),
        overrides: Mapping[str, ReacherReply] | None = None,
        secret: str | None = None,
    ) -> None:
        self.mailboxes = {k.lower(): v for k, v in (mailboxes or {}).items()}
        self.catch_all = {d.lower() for d in catch_all_domains}
        self.no_mx = {d.lower() for d in no_mx_domains}
        self.unknown = {d.lower() for d in unknown_domains}
        self.overrides = dict(overrides or {})
        self.secret = secret
        self.requests: list[str] = []
        self.headers: list[dict[str, str]] = []

    def verdict(self, email: str) -> ReacherReply:
        """Return what Reacher would answer for ``email``."""
        address = email.lower()
        if address in self.overrides:
            return self.overrides[address]
        domain = address.rpartition("@")[2]
        if domain in self.no_mx:
            return _reacher_body(address, "invalid", accepts_mail=False)
        if domain in self.unknown:
            return _reacher_body(address, "unknown")
        if domain in self.catch_all:
            return _reacher_body(address, "risky", catch_all=True)
        return _reacher_body(address, self.mailboxes.get(address, "invalid"))


def _reacher_body(
    email: str, reachable: str, *, catch_all: bool = False, accepts_mail: bool = True
) -> dict[str, JsonValue]:
    local, _, domain = email.partition("@")
    return {
        "input": email,
        "is_reachable": reachable,
        "misc": {"is_disposable": False, "is_role_account": local in {"hr", "careers", "jobs"}},
        "mx": {"accepts_mail": accepts_mail, "records": [f"mx.{domain}"] if accepts_mail else []},
        "smtp": {
            "can_connect_smtp": accepts_mail,
            "has_full_inbox": False,
            "is_catch_all": catch_all,
            "is_deliverable": reachable == "safe",
            "is_disabled": False,
        },
        "syntax": {"address": email, "domain": domain, "is_valid_syntax": True, "username": local},
    }


@contextmanager
def serve_reacher(fake: FakeReacher) -> Generator[str]:
    """Run ``fake`` on 127.0.0.1 in a thread and yield its base URL."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            fake.headers.append({k.lower(): v for k, v in self.headers.items()})
            if self.path != "/v0/check_email":
                self._reply(404, {"error": "not found"})
                return
            if fake.secret is not None and self.headers.get("x-reacher-secret") != fake.secret:
                self._reply(401, {"error": "unauthorized"})
                return
            payload = cast("dict[str, object]", json.loads(raw or b"{}"))
            email = str(payload.get("to_email", ""))
            fake.requests.append(email)
            verdict = fake.verdict(email)
            if isinstance(verdict, int):
                self._reply(verdict, {"error": "scripted status"})
            else:
                self._reply(200, dict(verdict))

        def _reply(self, status: int, body: Mapping[str, object]) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    try:
        host, port = server.server_address[0], server.server_address[1]
        yield f"http://{host!s}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextmanager
def serve_pages(pages: Mapping[str, str]) -> Generator[str]:
    """Serve ``{path: html}`` on 127.0.0.1 (a testbed-style LinkedIn stand-in)."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            body = pages.get(path)
            data = (body or "<html><body>not found</body></html>").encode()
            self.send_response(200 if body is not None else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    try:
        host, port = server.server_address[0], server.server_address[1]
        yield f"http://{host!s}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class StaticFactBanks:
    """A FactBankProvider holding one fact bank."""

    def __init__(self, bank: FactBank | None) -> None:
        self._bank = bank

    async def latest(self, member_id: str) -> FactBank | None:
        return self._bank if self._bank and self._bank.member_id == member_id else None

    async def get(self, member_id: str, version: int) -> FactBank | None:
        del version
        return await self.latest(member_id)

    async def save(self, fact_bank: FactBank) -> FactBank:
        self._bank = fact_bank
        return fact_bank


class StaticProfiles:
    """MemberProfiles with one member's contact info."""

    def __init__(self, member_id: str, contact: ContactInfo | None) -> None:
        self._member_id = member_id
        self._contact = contact

    async def contact_info(self, member_id: str) -> ContactInfo | None:
        return self._contact if member_id == self._member_id else None
