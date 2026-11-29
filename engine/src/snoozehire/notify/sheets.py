"""One-way Google Sheets sync through a service account (E7, X3, ADR-0008).

* The console table is the source of truth; this only mirrors it (engine -> sheet).
* The admin creates one Google service account once and stores its JSON key in the
  vault (server-level secret ``google/service_account_json``). Each member shares their
  own sheet with the service account's email and pastes the sheet ID in the console.
  There is no OAuth flow, so no public callback is needed.
* Each sync replaces the worksheet ``SnoozeHire`` with the header (``SHEET_COLUMNS``)
  plus one row per opportunity, written with ``value_input_option=RAW`` so untrusted
  posting text is never evaluated as a formula.
* gspread is synchronous, so writes run in a worker thread.
* The kill switch stops the sync like every other outbound write (H7). There is no
  policy side-effect kind for it yet (contract change request).

The real backend (:class:`GspreadBackend`) needs network and a real service account:
it is exercised only by ``pytest -m live``. Tests inject a fake :class:`SheetsBackend`.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from enum import Enum
from typing import Protocol, cast, runtime_checkable

import anyio.to_thread

from snoozehire.contracts._base import MemberId
from snoozehire.contracts.connectors import (
    SHEET_COLUMNS,
    SecretRef,
    SecretStore,
    SheetRow,
    SyncResult,
)
from snoozehire.contracts.errors import SecretUnavailable
from snoozehire.contracts.policy import KillSwitch

from .email_digest import MemberConfigs
from .whatsapp import SERVER_SECRETS_OWNER

__all__ = [
    "SERVICE_ACCOUNT_SECRET",
    "WORKSHEET_TITLE",
    "GoogleSheetsSync",
    "GspreadBackend",
    "SheetsBackend",
    "SheetsBackendFactory",
    "Worksheet",
    "cell_text",
    "row_values",
    "service_account_backend_factory",
]

WORKSHEET_TITLE = "SnoozeHire"
"""The worksheet the sync owns inside the member's spreadsheet."""

SERVICE_ACCOUNT_SECRET = SecretRef(
    member_id=SERVER_SECRETS_OWNER, name="google/service_account_json"
)
"""Where the admin stores the service account's JSON key (SEC1)."""


@runtime_checkable
class Worksheet(Protocol):
    """The part of a gspread worksheet the sync uses."""

    def clear(self) -> object:
        """Remove every value."""
        ...

    def update(
        self,
        values: list[list[str]],
        range_name: str | None = None,
        *,
        value_input_option: str | None = None,
    ) -> object:
        """Write ``values`` starting at ``range_name``."""
        ...


@runtime_checkable
class SheetsBackend(Protocol):
    """Opens (or creates) a worksheet in a spreadsheet the service account can edit."""

    def open_worksheet(self, sheet_id: str, title: str, *, rows: int, cols: int) -> Worksheet:
        """Return the worksheet ``title`` of spreadsheet ``sheet_id``, creating it."""
        ...


SheetsBackendFactory = Callable[[], Awaitable[SheetsBackend]]
"""Builds a backend on demand (reads the service account key from the vault)."""


def cell_text(value: object) -> str:
    """Render one cell as text: enums by value, datetimes in ISO 8601, None as empty."""
    if value is None:
        return ""
    if isinstance(value, Enum):
        return str(value.value)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def row_values(row: SheetRow) -> list[str]:
    """The row's cells in :data:`SHEET_COLUMNS` order."""
    return [cell_text(getattr(row, column)) for column in SHEET_COLUMNS]


class GspreadBackend:
    """The real backend over gspread and a service account (live-only)."""

    def __init__(self, service_account_info: dict[str, object]) -> None:
        import gspread  # local import: only live runs need it

        self._client = gspread.service_account_from_dict(service_account_info)

    def open_worksheet(self, sheet_id: str, title: str, *, rows: int, cols: int) -> Worksheet:
        """Open ``title`` in ``sheet_id``, adding the worksheet when missing."""
        from gspread.exceptions import WorksheetNotFound

        spreadsheet = self._client.open_by_key(sheet_id)
        try:
            sheet = spreadsheet.worksheet(title)
        except WorksheetNotFound:
            sheet = spreadsheet.add_worksheet(title=title, rows=rows, cols=cols)
        return _GspreadWorksheet(sheet)


class _GspreadWorksheet:
    """Adapts gspread's worksheet to :class:`Worksheet` with RAW writes."""

    def __init__(self, sheet: object) -> None:
        from gspread.worksheet import Worksheet as GWorksheet

        if not isinstance(sheet, GWorksheet):
            msg = "expected a gspread worksheet"
            raise TypeError(msg)
        self._sheet = sheet

    def clear(self) -> object:
        return self._sheet.clear()

    def update(
        self,
        values: list[list[str]],
        range_name: str | None = None,
        *,
        value_input_option: str | None = None,
    ) -> object:
        from gspread.utils import ValueInputOption

        option = ValueInputOption.raw if value_input_option in (None, "RAW") else None
        if option is None:
            msg = "only RAW writes are allowed (untrusted text must not become formulas)"
            raise ValueError(msg)
        return self._sheet.update(values, range_name, value_input_option=option)


def service_account_backend_factory(
    secrets: SecretStore, ref: SecretRef = SERVICE_ACCOUNT_SECRET
) -> SheetsBackendFactory:
    """A factory that reads the service account key from the vault on each sync."""

    async def build() -> SheetsBackend:
        raw = await secrets.get(ref)
        info: object = json.loads(raw.get_secret_value())
        if not isinstance(info, dict):
            msg = "the service account secret is not a JSON object"
            raise SecretUnavailable(msg)
        data = cast("dict[str, object]", info)
        return await anyio.to_thread.run_sync(GspreadBackend, data)

    return build


class GoogleSheetsSync:
    """:class:`~snoozehire.contracts.connectors.SheetSync` to the member's Google Sheet."""

    def __init__(
        self,
        *,
        configs: MemberConfigs,
        backend_factory: SheetsBackendFactory,
        kill_switch: KillSwitch,
        worksheet_title: str = WORKSHEET_TITLE,
    ) -> None:
        self._configs = configs
        self._backend_factory = backend_factory
        self._kill = kill_switch
        self._title = worksheet_title

    @property
    def name(self) -> str:
        """Destination name."""
        return "google_sheets"

    async def sync(self, member_id: MemberId, rows: Sequence[SheetRow]) -> SyncResult:
        """Replace the member's worksheet with ``rows`` (one-way). Nothing is written
        while the member's (or the global) kill switch is engaged (H7, rule 3)."""
        if await self._kill.is_engaged(member_id):
            return SyncResult(ok=False, detail="kill_switch")
        config = await self._configs.load(member_id)
        if config is None or not config.sheet.sync_enabled or not config.sheet.google_sheet_id:
            return SyncResult(ok=False, detail="sync_disabled")
        sheet_id = config.sheet.google_sheet_id
        values = [list(SHEET_COLUMNS), *(row_values(r) for r in rows)]
        try:
            backend = await self._backend_factory()
        except SecretUnavailable:
            return SyncResult(ok=False, detail="service_account_missing")

        def write() -> None:
            sheet = backend.open_worksheet(
                sheet_id, self._title, rows=max(len(values), 100), cols=len(SHEET_COLUMNS)
            )
            sheet.clear()
            sheet.update(values, "A1", value_input_option="RAW")

        try:
            await anyio.to_thread.run_sync(write)
        except Exception as exc:  # network, permissions, quota: report, never raise
            return SyncResult(ok=False, detail=f"error:{type(exc).__name__}")
        return SyncResult(ok=True, rows_written=len(rows))
