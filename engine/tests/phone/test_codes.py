"""Which text is the site's code, and the code in it (B4, SEC1). Synthetic texts only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from snoozehire.phone.codes import TextMessage, code_in, names_site, pick_code, site_words

ASKED = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
LATEST = ASKED + timedelta(minutes=5)
WORDS = site_words(company="Initech Pvt. Ltd.", employer_domain="initech.example")


def _text(body: str, *, sender: str = "VM-INITCH", after: int = 20) -> TextMessage:
    return TextMessage(ASKED + timedelta(seconds=after), body, sender)


def _pick(*texts: TextMessage, words: tuple[str, ...] = WORDS) -> str | None:
    return pick_code(list(texts), words, earliest=ASKED, latest=LATEST)


def test_site_words_from_company_domain_and_platform() -> None:
    assert WORDS == ("initech",)
    assert site_words(company="Globex Labs", employer_domain=None, platform="workday") == (
        "globex labs",
        "workday",
    )


def test_identity_providers_and_short_names_never_count() -> None:
    assert site_words(company="LinkedIn", employer_domain="linkedin.com") == ()
    assert site_words(company="Google", employer_domain="google.com") == ()
    assert site_words(company="HP", employer_domain=None) == ()


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ("Your Initech verification code is 482913.", "482913"),
        ("482913 is your OTP to sign in to Initech careers. Do not share it.", "482913"),
        ("Initech: use code 482 913 to verify your phone.", "482913"),
        ("Initech code: 4829. Valid for 10 minutes.", "4829"),
        ("Initech OTP:482913", "482913"),
    ],
)
def test_the_code_is_read_before_or_after_the_code_word(body: str, code: str) -> None:
    assert _pick(_text(body)) == code


def test_a_text_that_does_not_name_the_site_is_never_used() -> None:
    assert _pick(_text("Your verification code is 482913.", sender="AX-OTHERCO")) is None


def test_a_linkedin_pin_is_never_typed_into_a_careers_site() -> None:
    linkedin = _text("Asha, here's your PIN 368457", sender="LinkedIn")
    assert _pick(linkedin) is None
    assert _pick(linkedin, words=site_words(company="LinkedIn", employer_domain=None)) is None


def test_bank_and_payment_codes_are_never_used() -> None:
    for body in (
        "482913 is the OTP for your Initech card purchase of Rs. 4,500.",
        "Use OTP 482913 for UPI payment to Initech. Never share it.",
        "OTP 482913 for txn of ₹1,200 at INITECH STORE",
    ):
        assert _pick(_text(body)) is None, body


def test_password_reset_texts_are_never_used() -> None:
    assert _pick(_text("Initech: 482913 is your code to reset your password.")) is None


def test_masked_numbers_are_not_codes() -> None:
    body = "Initech: code 482913 was sent to your phone ending in 4321."
    assert _pick(_text(body)) == "482913"
    assert code_in("Initech code sent to XXXXXX4321") is None


def test_two_codes_mean_no_code() -> None:
    assert _pick(_text("Initech code 482913 (reference 551201)")) is None


def test_phone_numbers_and_years_far_from_the_code_word_are_ignored() -> None:
    body = "Your Initech code is 482913. Questions? Call 1800 419 2026 or write to us in 2026."
    assert _pick(_text(body)) == "482913"


def test_only_texts_in_the_window_count_and_the_newest_wins() -> None:
    old = _text("Your Initech code is 111111.", after=-120)
    first = _text("Your Initech code is 222222.", after=10)
    resent = _text("Your Initech code is 333333.", after=50)
    assert _pick(old) is None
    assert _pick(first, resent, old) == "333333"


def test_an_unclear_newest_text_does_not_fall_back_to_an_older_code() -> None:
    first = _text("Your Initech code is 222222.", after=10)
    unclear = _text("Initech code 482913 (reference 551201)", after=50)
    assert _pick(first, unclear) is None


def test_the_sender_name_can_name_the_site() -> None:
    assert _pick(_text("Your verification code is 482913.", sender="AD-INITECH")) == "482913"


def test_whole_words_only() -> None:
    assert not names_site("initechnology update", ["initech"])
    assert names_site("from INITECH.", ["initech"])


def test_the_text_never_shows_in_its_repr() -> None:
    assert "482913" not in repr(_text("Your Initech code is 482913."))


def test_no_site_words_no_code() -> None:
    assert _pick(_text("Your Initech code is 482913."), words=()) is None
