"""Which inputs take a one-time code (B4, SEC1): the shapes seen live, and the phone,
password and question fields that never do."""

from __future__ import annotations

import pytest

from snoozehire.browser.classify import ElementFacts
from snoozehire.browser.session import (
    _otp_box_refusal,  # pyright: ignore[reportPrivateUsage]
)


def _box(name: str, **values: object) -> ElementFacts:
    data: dict[str, object] = {"tag": "input", "editable": True, "name": name}
    data.update(values)
    return ElementFacts(**data)  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize(
    ("facts", "takes_code"),
    [
        # TurboHire, seen live: placeholder only, type=number, no maxlength.
        (_box("Enter the 6 digit code sent to your Email Id", type="number"), True),
        (_box("Enter the 6-digit code", inputmode="numeric", max_length=6), True),
        (_box("Enter the OTP sent to your mobile number", inputmode="numeric", max_length=6), True),
        (_box("Phone verification code", inputmode="numeric", max_length=6), True),
        (_box("Anything", autocomplete="one-time-code"), True),
        (_box("Phone number (for verification)", inputmode="numeric", max_length=6), False),
        (_box("Phone number (for verification)", type="tel"), False),
        (_box("Mobile (for verification)", inputmode="numeric", max_length=10), False),
        (_box("Mobile number for the 6 digit code", type="number"), False),
        (_box("Password", type="password", max_length=8), False),
        (_box("Verification code", type="tel"), False),  # tel alone is not numeric enough
        (_box("PIN code", inputmode="numeric", max_length=6), False),
        (_box("Enter the 6 digit code", tag="textarea", multiline=True), False),
        (_box("Enter the 6 digit code sent to you"), False),  # a long free-text field
    ],
)
def test_which_inputs_take_a_code(facts: ElementFacts, takes_code: bool) -> None:
    assert (_otp_box_refusal(facts) is None) is takes_code
