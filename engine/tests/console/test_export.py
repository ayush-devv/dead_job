"""CSV, XLSX and JSON exports, including spreadsheet formula injection (E7, PV4)."""

from __future__ import annotations

import csv
import io
import json

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from snoozehire.console.export import export_filename, safe_cell, to_csv, to_json, to_xlsx
from snoozehire.contracts._base import utc_now
from snoozehire.contracts.connectors import SHEET_COLUMNS, SheetRow
from snoozehire.contracts.jobs import LifecycleState
from tests.console.conftest import Env, seed

_EVIL = '=HYPERLINK("https://evil.example.com","click")'


def _row(company: str = "Acme Testbed", role: str = "Backend Engineer") -> SheetRow:
    return SheetRow(
        opportunity_id="opp-1",
        status=LifecycleState.SUBMITTED,
        company=company,
        role=role,
        location="Pune, India",
        ats_score=88.0,
        applied_at=utc_now(),
    )


@pytest.mark.parametrize("text", ["=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx"])
def test_safe_cell_neutralises_formula_starts(text: str) -> None:
    assert safe_cell(text) == f"'{text}"


def test_safe_cell_leaves_plain_text() -> None:
    assert safe_cell("Acme Testbed") == "Acme Testbed"
    assert safe_cell("") == ""


def test_csv_has_header_and_escaped_cells() -> None:
    content = to_csv([_row(company=_EVIL)])
    assert content.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"))))
    assert tuple(rows[0]) == SHEET_COLUMNS
    company = rows[1][SHEET_COLUMNS.index("company")]
    assert company == f"'{_EVIL}"
    assert rows[1][SHEET_COLUMNS.index("status")] == "submitted"
    assert rows[1][SHEET_COLUMNS.index("ats_score")] == "88"


def test_xlsx_cells_are_plain_strings_not_formulas() -> None:
    content = to_xlsx([_row(company=_EVIL)])
    sheet = load_workbook(io.BytesIO(content)).active
    assert sheet is not None
    header = [c.value for c in sheet[1]]
    assert tuple(header) == SHEET_COLUMNS
    cell = sheet.cell(row=2, column=SHEET_COLUMNS.index("company") + 1)
    assert cell.data_type == "s"
    assert cell.value == _EVIL


def test_json_round_trips_rows() -> None:
    data = json.loads(to_json([_row(), _row(role="Data Engineer")]))
    assert [d["role"] for d in data] == ["Backend Engineer", "Data Engineer"]
    assert SheetRow.model_validate(data[0]).status is LifecycleState.SUBMITTED


def test_export_filename() -> None:
    now = utc_now().replace(year=2026, month=11, day=29, hour=8, minute=5)
    assert export_filename("asha", "csv", now) == "snoozehire-asha-20261129-0805.csv"


@pytest.mark.parametrize(
    ("fmt", "media"),
    [
        ("csv", "text/csv"),
        ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("json", "application/json"),
    ],
)
def test_export_route_downloads_and_audits(
    laptop: TestClient, env: Env, fmt: str, media: str
) -> None:
    seed(env.store, "asha", "Backend Engineer", "Acme Testbed", state=LifecycleState.SUBMITTED)
    seed(env.store, "asha", "Data Engineer", "Beta Testbed")
    response = laptop.get(f"/sheet/export.{fmt}?state=submitted")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(media)
    assert "attachment" in response.headers["content-disposition"]
    assert f".{fmt}" in response.headers["content-disposition"]
    event = env.audit.events[-1]
    assert event.action == "console.export"
    assert event.target == fmt
    assert event.details["rows"] == 1
