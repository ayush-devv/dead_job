"""The CAPTCHA handoff wait can be set per install (SNOOZEHIRE_HANDOFF_WAIT_SECONDS)."""

from __future__ import annotations

import pytest

from snoozehire.browser.settings import HANDOFF_WAIT_ENV, handoff_wait_from_env


def test_unset_keeps_the_default() -> None:
    assert handoff_wait_from_env({}) is None


def test_a_number_of_seconds_is_read() -> None:
    assert handoff_wait_from_env({HANDOFF_WAIT_ENV: "540"}) == 540


@pytest.mark.parametrize("raw", ["541", "-1", "nine", "1.5"])
def test_other_values_are_refused(raw: str) -> None:
    with pytest.raises(ValueError, match=HANDOFF_WAIT_ENV):
        handoff_wait_from_env({HANDOFF_WAIT_ENV: raw})
