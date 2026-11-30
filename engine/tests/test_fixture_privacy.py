"""Fixtures, tests and package source carry no contact details a real person could own
(BUILD_BRIEF rule 5 and the privacy review lens).

Synthetic addresses use reserved domains (``example.com``, ``*.example``). Where a test
needs a real personal-mail provider (``is_free_mail``, scam flags, genuineness), the
address is on gmail.com with a local part Gmail can't issue: Gmail usernames allow only
letters, digits and periods, so an underscore makes the account impossible. Phone
numbers come from the fictional NANP 555-01xx range; the scanner's own positive vectors
use Ofcom's reserved London drama range, or repeated digits for India, which has no
fictional range.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from snoozehire.outreach.addresses import FREE_MAIL_DOMAINS

REPO_ROOT = Path(__file__).resolve().parents[2]
SCANNED_ROOTS = ("engine/src", "engine/tests", "testbed")
SKIPPED_DIRS = frozenset({"__pycache__", ".pytest_cache", "node_modules"})

GMAIL_DOMAINS = frozenset({"gmail.com", "googlemail.com"})
_GMAIL_ISSUABLE = re.compile(r"[a-z0-9.]+")
"""A local part made only of these characters could be a real Gmail username."""

_EMAIL = re.compile(
    r"(?<![\w.+%-])([a-z0-9][a-z0-9._%+-]*)@([a-z0-9-]+(?:\.[a-z0-9-]+)+)", re.IGNORECASE
)
_INTERNATIONAL = re.compile(r"(?<![\w+])\+\d[\d\s().-]{6,}\d")
_INDIAN_MOBILE = re.compile(r"(?<![\w/=.-])(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?![\w])")
_FICTIONAL_NANP = re.compile(r"1(?:[2-9]\d\d)?55501\d\d\d*")
"""Country code 1, then 555-01xx (the suite's form) or NXX-555-01xx (NANP's fictional range)."""


def _text_files() -> Iterator[tuple[str, str]]:
    for root in SCANNED_ROOTS:
        for path in sorted((REPO_ROOT / root).rglob("*")):
            if not path.is_file() or SKIPPED_DIRS.intersection(path.parts):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue  # binary fixtures (PDF, DOCX, images)
            yield path.relative_to(REPO_ROOT).as_posix(), text


def gmail_could_issue(local_part: str) -> bool:
    """True when ``local_part`` is a username Gmail could give a real person."""
    return _GMAIL_ISSUABLE.fullmatch(local_part.lower()) is not None


def is_fictional_phone(number: str) -> bool:
    """True for numbers in the fictional 555-01xx range or with no country code (``+0``)."""
    digits = re.sub(r"\D", "", number)
    return digits.startswith("0") or _FICTIONAL_NANP.fullmatch(digits) is not None


def personal_mail_hits(text: str) -> list[str]:
    """Addresses on personal-mail providers that a real person could own."""
    hits: list[str] = []
    for match in _EMAIL.finditer(text):
        local, domain = match.group(1), match.group(2).lower()
        if domain not in FREE_MAIL_DOMAINS:
            continue
        if domain not in GMAIL_DOMAINS or gmail_could_issue(local):
            hits.append(match.group(0))
    return hits


def phone_hits(text: str) -> list[str]:
    """Real-format phone numbers: Indian mobiles, or international numbers outside 555-01xx."""
    hits = [m.group(0).strip() for m in _INDIAN_MOBILE.finditer(text)]
    hits += [
        m.group(0) for m in _INTERNATIONAL.finditer(text) if not is_fictional_phone(m.group(0))
    ]
    return list(dict.fromkeys(hits))


def test_the_checks_tell_real_from_impossible_contacts() -> None:
    at = "@"
    assert gmail_could_issue("sam.seeker")
    assert not gmail_could_issue("sam_seeker_fixture")
    assert not gmail_could_issue("mailer-daemon")
    assert personal_mail_hits(f"mail hr.desk{at}Gmail.com now") == [f"hr.desk{at}Gmail.com"]
    assert personal_mail_hits(f"mail hr_desk{at}gmail.com or x{at}globex.example") == []
    assert personal_mail_hits(f"mail me_fixture{at}yahoo.com") == [f"me_fixture{at}yahoo.com"]
    # Synthetic Indian-mobile vectors: India reserves no fictional range, so the digits are
    # deliberately repeated to give the right shape without a plausible subscriber number.
    # They are assembled at runtime only because the literal would trip the repo scan below.
    mobile = "+91 " + "9" * 5 + " " + "0" * 5
    assert phone_hits(f"WhatsApp {mobile} now") == [mobile]
    bare_mobile = "9" * 5 + "-" + "0" * 5
    assert phone_hits(f"call {bare_mobile}") == [bare_mobile]
    assert phone_hits("WhatsApp +1 555 0100 199, +1-555-0100 or +1 202 555 0123") == []
    assert phone_hits("dial +44 20" + "79 460000") == ["+44 20" + "79 460000"]
    assert phone_hits("post 7400000000000000003 at /jobs/view/4100000001/") == []


@pytest.mark.parametrize("kind", ["email", "phone"])
def test_repo_text_has_no_real_contact_details(kind: str) -> None:
    check = personal_mail_hits if kind == "email" else phone_hits
    found = {f"{rel}: {hit}" for rel, text in _text_files() for hit in check(text)}
    assert not found, sorted(found)
