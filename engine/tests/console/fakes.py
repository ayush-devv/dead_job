"""Test doubles for the console and notifier tests (no network, no real accounts)."""

from __future__ import annotations

import itertools
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from pydantic import SecretStr

from snoozehire.console.ports import ResumeImportSummary
from snoozehire.contracts.connectors import (
    ConnectorHealth,
    MailFilter,
    MailMessage,
    OtpRequest,
    OtpResult,
    OutgoingEmail,
    SecretRef,
    SendResult,
)
from snoozehire.contracts.errors import SecretUnavailable
from snoozehire.contracts.policy import ModuleName
from snoozehire.contracts.resume import ImportFormat
from snoozehire.contracts.tools import SendStatus

__all__ = [
    "FakeMailConnector",
    "FakeResumeImporter",
    "FakeSheetsBackend",
    "FakeSignInLauncher",
    "FakeWorksheet",
    "InMemorySecretStore",
    "RecordingRunController",
    "StaticHealthProbe",
]


class InMemorySecretStore:
    """A :class:`SecretStore` in a dict that counts reads (the console must never read)."""

    def __init__(self, values: Mapping[str, str] | None = None) -> None:
        self._values: dict[str, SecretStr] = {k: SecretStr(v) for k, v in (values or {}).items()}
        self.reads: list[str] = []

    async def get(self, ref: SecretRef) -> SecretStr:
        self.reads.append(ref.uri)
        value = self._values.get(ref.uri)
        if value is None:
            raise SecretUnavailable(ref.uri)
        return value

    async def put(self, ref: SecretRef, value: SecretStr) -> None:
        self._values[ref.uri] = value

    async def delete(self, ref: SecretRef) -> None:
        self._values.pop(ref.uri, None)

    async def exists(self, ref: SecretRef) -> bool:
        return ref.uri in self._values

    def peek(self, uri: str) -> str | None:
        """Test-only read that does not count as a console read."""
        value = self._values.get(uri)
        return value.get_secret_value() if value is not None else None


@dataclass
class RecordingRunController:
    """A :class:`RunController` that records what the console asked for."""

    runs: list[tuple[str, ModuleName | None]] = field(
        default_factory=list[tuple[str, ModuleName | None]]
    )
    resumed: list[tuple[str, str, str | None, dict[str, str]]] = field(
        default_factory=list[tuple[str, str, str | None, dict[str, str]]]
    )
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    async def run_now(self, member_id: str, module: ModuleName | None) -> str:
        self.runs.append((member_id, module))
        return f"run-{next(self._ids)}"

    async def resume_parked(
        self,
        member_id: str,
        opportunity_id: str,
        *,
        step: str | None,
        inputs: Mapping[str, str],
    ) -> None:
        self.resumed.append((member_id, opportunity_id, step, dict(inputs)))


class FakeResumeImporter:
    """A :class:`ResumeImporter` that counts skill-like lines of a text resume."""

    def __init__(self) -> None:
        self.imports: list[tuple[str, str, int, ImportFormat]] = []
        self._latest: dict[str, ResumeImportSummary] = {}

    async def import_resume(
        self, member_id: str, file_name: str, content: bytes, fmt: ImportFormat
    ) -> ResumeImportSummary:
        if b"UNREADABLE" in content:
            msg = "no text found in the file"
            raise ValueError(msg)
        self.imports.append((member_id, file_name, len(content), fmt))
        text = content.decode("utf-8", "replace")
        skills = [line[2:].strip() for line in text.splitlines() if line.startswith("- ")]
        summary = ResumeImportSummary(
            file_name=file_name, format=fmt, facts=len(skills), skills=skills, fact_bank_version=1
        )
        self._latest[member_id] = summary
        return summary

    async def latest(self, member_id: str) -> ResumeImportSummary | None:
        return self._latest.get(member_id)


class StaticHealthProbe:
    """A :class:`HealthProbe` returning fixed results."""

    def __init__(
        self,
        server: Sequence[ConnectorHealth] = (),
        member: Mapping[str, Sequence[ConnectorHealth]] | None = None,
    ) -> None:
        self._server = list(server)
        self._member = {k: list(v) for k, v in (member or {}).items()}

    async def check(self, member_id: str | None) -> list[ConnectorHealth]:
        if member_id is None:
            return list(self._server)
        return list(self._member.get(member_id, []))


class FakeSignInLauncher:
    """A :class:`SignInLauncher` that records requests."""

    def __init__(self) -> None:
        self.opened: list[tuple[str, str]] = []

    async def open_sign_in(self, member_id: str, site: str) -> str:
        self.opened.append((member_id, site))
        return f"A browser window opened for {site}. Sign in there, then come back."


class FakeMailConnector:
    """A :class:`MailConnector` that records sends; a repeated Message-ID is a duplicate."""

    def __init__(self, *, status: SendStatus = SendStatus.SENT, fail: bool = False) -> None:
        self.sent: list[OutgoingEmail] = []
        self._status = status
        self._fail = fail

    @property
    def name(self) -> str:
        return "fake_mail"

    async def fetch_otp(self, request: OtpRequest) -> OtpResult:
        del request
        return OtpResult(found=False, reads_used=0)

    async def fetch_job_mail(self, mail_filter: MailFilter) -> list[MailMessage]:
        del mail_filter
        return []

    async def send(self, message: OutgoingEmail) -> SendResult:
        if self._fail:
            msg = "smtp connection dropped"
            raise ConnectionError(msg)
        if any(m.message_id == message.message_id for m in self.sent):
            return SendResult(status=SendStatus.DUPLICATE, message_id=message.message_id)
        if self._status is SendStatus.SENT:
            self.sent.append(message)
        return SendResult(status=self._status, message_id=message.message_id)

    async def health(self) -> ConnectorHealth:
        return ConnectorHealth(name=self.name, ok=True)


class FakeWorksheet:
    """Records clear/update calls like a gspread worksheet."""

    def __init__(self) -> None:
        self.values: list[list[str]] = []
        self.cleared = 0
        self.options: list[str | None] = []

    def clear(self) -> object:
        self.cleared += 1
        self.values = []
        return {}

    def update(
        self,
        values: list[list[str]],
        range_name: str | None = None,
        *,
        value_input_option: str | None = None,
    ) -> object:
        del range_name
        self.values = [list(v) for v in values]
        self.options.append(value_input_option)
        return {}


class FakeSheetsBackend:
    """A :class:`SheetsBackend` holding worksheets in memory."""

    def __init__(self, *, fail: bool = False) -> None:
        self.sheets: dict[tuple[str, str], FakeWorksheet] = {}
        self._fail = fail

    def open_worksheet(self, sheet_id: str, title: str, *, rows: int, cols: int) -> FakeWorksheet:
        del rows, cols
        if self._fail:
            msg = "permission denied"
            raise PermissionError(msg)
        return self.sheets.setdefault((sheet_id, title), FakeWorksheet())
