"""A number typed into a field with a length limit keeps its amount."""

from __future__ import annotations

import pytest

from snoozehire.browser.session import fit_to_length
from snoozehire.contracts.tools import ActAction, ActInput
from tests.browser.conftest import Harness


@pytest.mark.parametrize(
    ("value", "limit", "typed"),
    [
        ("12.75", 3, "13"),
        ("12.75", 4, "12.8"),
        ("12.75", 5, "12.75"),
        ("12.75", None, "12.75"),
        ("125", 2, "125"),  # never another amount: left whole, so typing it fails
        ("99.6", 2, "99.6"),
        ("Pune, Maharashtra", 4, "Pune"),
    ],
)
def test_fit_to_length(value: str, limit: int | None, typed: str) -> None:
    assert fit_to_length(value, limit) == typed


@pytest.mark.slow
async def test_a_decimal_is_rounded_to_fit_never_cut(harness: Harness) -> None:
    """Seen live: a CTC of 12.75 typed into a 3-character "LPA" field read "12." and the
    page then showed 0."""
    session = await harness.open("pages/ctc_maxlength.html")
    out = await session.act(ActInput(target="css=#ctc", action=ActAction.TYPE, value="12.75"))
    assert out.ok, out
    assert await session.page.input_value("#ctc") == "13"
    out = await session.act(ActInput(target="css=#years", action=ActAction.TYPE, value="125"))
    assert not out.ok
    assert "does not fit" in out.detail
    assert await session.page.input_value("#years") == ""
