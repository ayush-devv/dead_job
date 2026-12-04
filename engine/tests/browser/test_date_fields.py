"""Date fields and date pickers: ``act type`` with a traced date sets the field the way
the field wants it (seen live: a picker took typed text but kept no date, and its month
and year selects were refused as untraced). Synthetic fixture, made-up dates only."""

from __future__ import annotations

from datetime import date

import pytest

from snoozehire.browser.dates import DateFormat, date_readings, field_format
from snoozehire.browser.values import KnownValues
from snoozehire.contracts.errors import GateRefusalCode
from snoozehire.contracts.tools import ActAction, ActInput
from tests.browser.conftest import Harness

PAGE = "pages/date_widgets.html"
SAVED = "1990-02-14"
"""A made-up date the run looked up (as the member's answer is saved)."""


def _known() -> KnownValues:
    known = KnownValues()
    known.add_answer("Date of Birth", SAVED)
    return known


def _type(target: str, value: str) -> ActInput:
    return ActInput(target=target, action=ActAction.TYPE, value=value)


# --------------------------------------------------------------------------- parsing


def test_date_readings() -> None:
    assert date_readings("1990-02-14") == {date(1990, 2, 14)}
    assert date_readings("14/02/1990") == {date(1990, 2, 14)}
    assert date_readings("03/04/1990") == {date(1990, 4, 3), date(1990, 3, 4)}
    assert date_readings("14 Feb 1990") == {date(1990, 2, 14)}
    assert date_readings("February 14th, 1990") == {date(1990, 2, 14)}
    assert date_readings("14-feb-1990") == {date(1990, 2, 14)}
    assert date_readings("30/02/1990") == set()
    assert date_readings("Pune") == set()
    assert date_readings("4") == set()
    assert date_readings("Choose Wednesday, February 14th, 1990") == set()


def test_field_formats() -> None:
    assert field_format("Date of joining (DD/MM/YYYY)") == field_format("dd/mm/yyyy")
    day_first = field_format("dd/mm/yyyy")
    assert day_first == DateFormat(order=("d", "m", "y"), separator="/")
    assert day_first.format(date(1990, 2, 4)) == "04/02/1990"
    assert day_first.read("03/04/1990") == date(1990, 4, 3)
    month_first = field_format("MM-DD-YYYY")
    assert month_first is not None
    assert month_first.format(date(1990, 2, 4)) == "02-04-1990"
    assert month_first.read("03-04-1990") == date(1990, 3, 4)
    iso = field_format("YYYY-MM-DD")
    assert iso is not None
    assert iso.format(date(1990, 2, 4)) == "1990-02-04"
    named = field_format("DD-MMM-YYYY")
    assert named is not None
    assert named.format(date(1990, 2, 4)) == "04-Feb-1990"
    assert field_format("Pick a date") is None
    assert field_format("") is None


def test_a_date_in_another_shape_is_traced_only_when_it_is_the_same_date() -> None:
    known = _known()
    assert known.traces_text("14/02/1990")
    assert known.traces_text("02/14/1990")
    assert known.traces_text("14 February 1990")
    assert not known.traces_text("15/02/1990")
    assert not known.traces_text("1990-02-15")


# --------------------------------------------------------------------------- the browser

slow = pytest.mark.slow


@slow
async def test_a_picker_that_keeps_only_its_own_format_gets_the_date_in_it(
    harness: Harness,
) -> None:
    session = await harness.open(PAGE)
    session.require_traced_answers(_known())
    out = await session.act(_type("css=#dob", SAVED))
    assert out.ok, out
    assert await session.page.input_value("#dob") == "14/02/1990"


@slow
async def test_a_read_only_picker_is_set_through_its_month_year_and_day(
    harness: Harness,
) -> None:
    session = await harness.open(PAGE)
    session.require_traced_answers(_known())
    out = await session.act(_type("css=#start", SAVED))
    assert out.ok, out
    assert await session.page.input_value("#start") == "14/02/1990"
    # The form's own year select was never touched.
    assert await session.page.input_value("#graduation_year") == "Select"


@slow
async def test_a_masked_input_is_typed_key_by_key(harness: Harness) -> None:
    session = await harness.open(PAGE)
    session.require_traced_answers(_known())
    out = await session.act(_type("css=#masked", SAVED))
    assert out.ok, out
    assert await session.page.input_value("#masked") == "14/02/1990"


@slow
async def test_a_native_date_input_takes_the_iso_date(harness: Harness) -> None:
    session = await harness.open(PAGE)
    session.require_traced_answers(_known())
    out = await session.act(_type("css=#native", "14/02/1990"))
    assert out.ok, out
    assert await session.page.input_value("#native") == SAVED


@slow
async def test_an_untraced_date_is_still_refused(harness: Harness) -> None:
    session = await harness.open(PAGE)
    session.require_traced_answers(_known())
    out = await session.act(_type("css=#start", "1991-03-15"))
    assert out.refused is GateRefusalCode.UNTRACED_ANSWER, out
    assert await session.page.input_value("#start") == ""


@slow
async def test_a_date_that_reads_two_ways_is_not_guessed(harness: Harness) -> None:
    session = await harness.open(PAGE)
    out = await session.act(_type("css=#native", "03/04/1990"))
    assert not out.ok
    assert "YYYY-MM-DD" in out.detail
    assert await session.page.input_value("#native") == ""
    # The field's own format decides: its label's DD/MM/YYYY reads it as 3 April.
    out = await session.act(_type("css=#masked", "03/04/1990"))
    assert out.ok, out
    assert await session.page.input_value("#masked") == "03/04/1990"


@slow
async def test_a_picker_that_takes_nothing_reports_a_problem(harness: Harness) -> None:
    session = await harness.open(PAGE)
    session.require_traced_answers(_known())
    await session.page.evaluate(
        "() => { const s = document.getElementById('start');"
        " s.addEventListener('click', (e) => e.stopImmediatePropagation(), true);"
        " s.addEventListener('focus', (e) => e.stopImmediatePropagation(), true); }"
    )
    out = await session.act(_type("css=#start", SAVED))
    assert not out.ok
    assert "calendar" in out.detail
