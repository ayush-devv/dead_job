"""CSV, XLSX and JSON exports of the monitoring sheet (E7, PV4).

Company names, titles and locations come from untrusted postings, so spreadsheet
formula injection is blocked: CSV cells that would start a formula are prefixed with an
apostrophe (OWASP), and XLSX cells are written with an explicit string type so a
spreadsheet app never evaluates them.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Sequence
from datetime import datetime

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import Cell

from snoozehire.contracts.connectors import SHEET_COLUMNS, SheetRow
from snoozehire.notify.sheets import row_values

__all__ = [
    "FORMULA_PREFIXES",
    "export_filename",
    "safe_cell",
    "to_csv",
    "to_json",
    "to_xlsx",
]

FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")
"""Leading characters that make a spreadsheet treat a cell as a formula."""


def safe_cell(text: str) -> str:
    """Neutralise a CSV cell that would otherwise start a formula."""
    return f"'{text}" if text.startswith(FORMULA_PREFIXES) else text


def to_csv(rows: Sequence[SheetRow]) -> bytes:
    """The sheet as UTF-8 CSV with a BOM (so spreadsheet apps detect the encoding)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(SHEET_COLUMNS)
    for row in rows:
        writer.writerow([safe_cell(v) for v in row_values(row)])
    return buffer.getvalue().encode("utf-8-sig")


def to_xlsx(rows: Sequence[SheetRow]) -> bytes:
    """The sheet as an XLSX workbook with every cell stored as plain text."""
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("SnoozeHire")
    sheet.append(list(SHEET_COLUMNS))
    for row in rows:
        cells: list[Cell] = []
        for value in row_values(row):
            cell = WriteOnlyCell(sheet, value=value)
            cell.data_type = "s"
            cells.append(cell)
        sheet.append(cells)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def to_json(rows: Sequence[SheetRow]) -> bytes:
    """The sheet as a JSON array of row objects."""
    payload = [row.model_dump(mode="json") for row in rows]
    return json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")


def export_filename(member_id: str, extension: str, now: datetime) -> str:
    """``snoozehire-<member>-<YYYYMMDD-HHMM>.<ext>``."""
    return f"snoozehire-{member_id}-{now.strftime('%Y%m%d-%H%M')}.{extension}"
