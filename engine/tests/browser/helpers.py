"""Test helpers for the browser module: a local fixture HTTP server and simple fakes.

Everything runs on loopback only (BUILD_BRIEF rule 2). The persona is Asha Test.
"""

from __future__ import annotations

import hashlib
import ssl
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar, cast

from pydantic import SecretStr

from snoozehire.contracts.adapters import ApplyJob
from snoozehire.contracts.connectors import (
    ConnectorHealth,
    MailFilter,
    MailMessage,
    OtpRequest,
    OtpResult,
    OutgoingEmail,
    PortalAccount,
    SecretRef,
    SendResult,
)
from snoozehire.contracts.errors import SecretUnavailable
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    ParkInfo,
    PortalKind,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.policy import IdempotencyKey
from snoozehire.contracts.resume import OutputFormat, ResumeArtifact
from snoozehire.contracts.tools import SendStatus

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "browser"
MEMBER = "asha"
OTP_CODE = "246810"
PASSWORD = "Asha-Test-Pa55!"


# --------------------------------------------------------------------------- HTTP server


@dataclass
class Hit:
    """One request the fixture server saw."""

    method: str
    path: str
    host: str
    body: bytes = b""


@dataclass
class ServerState:
    """Mutable routing state shared with the handler threads."""

    root: Path
    post_routes: dict[str, str] = field(default_factory=dict[str, str])
    post_json: dict[str, tuple[int, str]] = field(default_factory=dict[str, tuple[int, str]])
    """POST path -> (status, JSON body) of an API answer (a site's own apply call)."""
    status: dict[str, int] = field(default_factory=dict[str, int])
    redirects: dict[str, str] = field(default_factory=dict[str, str])
    """GET path -> ``Location`` of a 302 (``{port}`` is replaced by the server's port)."""
    hits: list[Hit] = field(default_factory=list[Hit])
    lock: threading.Lock = field(default_factory=threading.Lock)

    def posts(self, path: str) -> list[Hit]:
        """POST hits on ``path``."""
        with self.lock:
            return [h for h in self.hits if h.method == "POST" and h.path == path]


class _Handler(BaseHTTPRequestHandler):
    state: ClassVar[ServerState]

    def log_message(self, format: str, *args: object) -> None:
        return

    def _record(self, body: bytes = b"") -> None:
        with self.state.lock:
            self.state.hits.append(
                Hit(self.command, self.path.split("?", 1)[0], self.headers.get("Host", ""), body)
            )

    def do_GET(self) -> None:
        self._record()
        path = self.path.split("?", 1)[0]
        redirect = self.state.redirects.get(path)
        if redirect is not None:
            self.send_response(302)
            port = cast("ThreadingHTTPServer", self.server).server_port
            self.send_header("Location", redirect.replace("{port}", str(port)))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        target = (self.state.root / path.lstrip("/")).resolve()
        if not target.is_file() or self.state.root not in target.parents:
            self.send_error(404)
            return
        data = target.read_bytes()
        self.send_response(self.state.status.get(path, 200))
        kind = {
            ".html": "text/html; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
        }.get(target.suffix, "application/octet-stream")
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self._record(body)
        path = self.path.split("?", 1)[0]
        answer = self.state.post_json.get(path)
        if answer is not None:
            data = answer[1].encode()
            self.send_response(answer[0])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        location = self.state.post_routes.get(path)
        if location is None:
            self.send_error(404)
            return
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()


def _self_signed(hosts: tuple[str, ...], folder: Path) -> tuple[Path, Path]:
    """A throwaway certificate and key for ``hosts`` (tests only, loopback only)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hosts[0])])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(h) for h in hosts]), False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = folder / "fixture-cert.pem", folder / "fixture-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class FixtureServer:
    """A threaded HTTP server on 127.0.0.1 serving ``engine/tests/fixtures/browser``,
    plus the same files over HTTPS for ``secure_hosts``: names Chromium only opens over
    HTTPS (built-in HSTS, as for the fictional Naukri pages), with a throwaway
    certificate the test browser does not check."""

    def __init__(self, root: Path = FIXTURES, *, secure_hosts: tuple[str, ...] = ()) -> None:
        self.state = ServerState(root=root.resolve())
        handler = type("Handler", (_Handler,), {"state": self.state})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self._server.server_address[1]
        self._servers = [self._server]
        self.secure_hosts = secure_hosts
        self.secure_port = 0
        self._certs = tempfile.TemporaryDirectory(prefix="snoozehire-fixture-tls-")
        if secure_hosts:
            cert, key = _self_signed(secure_hosts, Path(self._certs.name))
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            secure = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            secure.socket = context.wrap_socket(secure.socket, server_side=True)
            self.secure_port = secure.server_address[1]
            self._servers.append(secure)
        self._threads = [
            threading.Thread(target=s.serve_forever, daemon=True) for s in self._servers
        ]

    def start(self) -> FixtureServer:
        """Start serving in daemon threads."""
        for thread in self._threads:
            thread.start()
        return self

    def stop(self) -> None:
        """Stop the servers."""
        for server in self._servers:
            server.shutdown()
            server.server_close()
        self._certs.cleanup()

    def url(self, path: str, *, host: str = "127.0.0.1") -> str:
        """Absolute URL of ``path`` on ``host`` (both loopback names reach this server;
        a secure host is served over HTTPS)."""
        if host in self.secure_hosts:
            return f"https://{host}:{self.secure_port}/{path.lstrip('/')}"
        return f"http://{host}:{self.port}/{path.lstrip('/')}"


# --------------------------------------------------------------------------- fakes


class ReadyGate:
    """An ATS gate with a fixed answer."""

    def __init__(self, ready: bool = True) -> None:
        self.ready_value = ready

    async def ready(self, job: ApplyJob) -> bool:
        del job
        return self.ready_value


class RecordingEvents:
    """:class:`~snoozehire.browser.services.ApplyEvents` that records calls."""

    def __init__(self, *, already: bool = False) -> None:
        self.already = already
        self.calls: list[tuple[str, str]] = []
        self.parks: list[ParkInfo] = []

    async def submitted(self, job: ApplyJob, *, unplanned: bool, confirmation: str) -> None:
        del job
        self.calls.append(("submitted_unplanned" if unplanned else "submitted", confirmation))

    async def unknown(self, job: ApplyJob, *, detail: str) -> None:
        del job
        self.calls.append(("unknown", detail))

    async def parked(self, job: ApplyJob, info: ParkInfo) -> None:
        del job
        self.parks.append(info)
        self.calls.append(("parked", info.reason.value))

    async def already_submitted(self, job: ApplyJob) -> bool:
        del job
        return self.already


class FakeMail:
    """A :class:`~snoozehire.contracts.connectors.MailConnector` with one OTP mail."""

    def __init__(self, *, code: str | None = OTP_CODE, link: str | None = None) -> None:
        self.code = code
        self.link = link
        self.requests: list[OtpRequest] = []

    @property
    def name(self) -> str:
        return "fake_mail"

    async def fetch_otp(self, request: OtpRequest) -> OtpResult:
        self.requests.append(request)
        if self.code is None and self.link is None:
            return OtpResult(found=False, reads_used=request.max_reads)
        return OtpResult(
            found=True,
            code=SecretStr(self.code) if self.code else None,
            link=SecretStr(self.link) if self.link else None,
            reads_used=1,
            message_id="<otp-1@acme.test>",
        )

    async def fetch_job_mail(self, mail_filter: MailFilter) -> list[MailMessage]:
        del mail_filter
        return []

    async def send(self, message: OutgoingEmail) -> SendResult:
        return SendResult(status=SendStatus.REFUSED, message_id=message.message_id)

    async def health(self) -> ConnectorHealth:
        return ConnectorHealth(name="fake_mail", ok=True)


class FakeSecrets:
    """An in-memory :class:`~snoozehire.contracts.connectors.SecretStore`."""

    def __init__(self) -> None:
        self.values: dict[str, SecretStr] = {}

    async def get(self, ref: SecretRef) -> SecretStr:
        try:
            return self.values[ref.uri]
        except KeyError:
            raise SecretUnavailable(ref.uri) from None

    async def put(self, ref: SecretRef, value: SecretStr) -> None:
        self.values[ref.uri] = value

    async def delete(self, ref: SecretRef) -> None:
        self.values.pop(ref.uri, None)

    async def exists(self, ref: SecretRef) -> bool:
        return ref.uri in self.values


class StaticAccounts:
    """An :class:`~snoozehire.browser.services.AccountLookup` with fixed accounts."""

    def __init__(self, accounts: list[PortalAccount]) -> None:
        self.accounts = accounts

    async def account_for(self, member_id: str, host: str) -> PortalAccount | None:
        for account in self.accounts:
            if account.member_id == member_id and account.host == host:
                return account
        return None


# --------------------------------------------------------------------------- builders


def resume_artifact(
    tmp: Path, *, content: bytes = b"%PDF-1.4\n% Asha Test resume\n"
) -> ResumeArtifact:
    """A small fake PDF resume with its real SHA-256 (C10)."""
    path = tmp / "asha_test_resume.pdf"
    path.write_bytes(content)
    return ResumeArtifact(
        path=str(path),
        sha256=hashlib.sha256(content).hexdigest(),
        format=OutputFormat.PDF,
        page_count=1,
    )


def make_job(
    apply_url: str,
    tmp: Path,
    *,
    opportunity_id: str = "opp-1",
    allowed_hosts: list[str] | None = None,
    approved_hosts: list[str] | None = None,
    portal: PortalKind = PortalKind.TESTBED,
    dry_run: bool = False,
    company: str = "Acme Careers Testbed",
) -> ApplyJob:
    """An :class:`ApplyJob` for Asha on a local fixture page."""
    posting = JobPosting(
        title="Backend Engineer II",
        company=company,
        description="Python, FastAPI, PostgreSQL.",
        apply_route=ApplyRoute(kind=ApplyRouteKind.EXTERNAL_PORTAL, url=apply_url, portal=portal),
        source_refs=[SourceRef(source=SourceKind.TESTBED, source_job_id=opportunity_id)],
    )
    return ApplyJob(
        member_id=MEMBER,
        opportunity_id=opportunity_id,
        posting=posting,
        apply_url=apply_url,
        portal=portal,
        allowed_hosts=allowed_hosts or ["127.0.0.1"],
        approved_hosts=approved_hosts or [],
        idempotency_key=IdempotencyKey.for_submit(MEMBER, opportunity_id),
        resume=resume_artifact(tmp),
        country="IN",
        dry_run=dry_run,
    )


def fixed_clock() -> datetime:
    """A fixed, timezone-aware clock for evidence names."""
    return datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
