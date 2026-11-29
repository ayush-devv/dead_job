"""Pure rule tests, no browser: pinning, gate classification, BF2, walls, interception,
form parsing and the field vocabulary (ADR-0005, BF2, BF5, BF7, S7)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from snoozehire.adapters.base import answer_text, match_choice
from snoozehire.adapters.fields import id_upload_reason, question_key, sensitive_reason
from snoozehire.adapters.forms import Choice, FieldKind, find_button, parse_fields
from snoozehire.browser.classify import (
    ElementFacts,
    VerdictReason,
    classify_control,
    is_review_step,
)
from snoozehire.browser.confirm import detect_confirmation
from snoozehire.browser.hosts import (
    HostPin,
    LiveSitesDisabled,
    host_matches,
    is_loopback_host,
    pins_for_job,
)
from snoozehire.browser.interception import is_submission_request
from snoozehire.browser.walls import PageMarkers, WallKind, detect_wall, raise_for_wall
from snoozehire.contracts.errors import AccountHealthWarning, Blocked, DomainNotAllowed, Parked
from snoozehire.contracts.jobs import ParkReason, PortalKind

FIXTURES = Path(__file__).parents[1] / "fixtures" / "browser"


# --------------------------------------------------------------------------- hosts


def test_host_matching_and_pins() -> None:
    assert host_matches("boards.greenhouse.io", "greenhouse.io")
    assert not host_matches("greenhouse.io.evil.example", "greenhouse.io")
    assert not host_matches("evilgreenhouse.io", "greenhouse.io")
    assert not host_matches("127.0.0.2", "127.0.0.1")
    pins = pins_for_job(
        apply_url="https://careers.acme.test/jobs/1",
        allowed_hosts=["acme.test"],
        portal=PortalKind.WORKDAY,
    )
    assert {"careers.acme.test", "acme.test", "myworkdayjobs.com", "lever.co"} <= pins
    assert "linkedin.com" not in pins
    only = pins_for_job(
        apply_url="https://www.linkedin.com/jobs/view/1",
        allowed_hosts=[],
        portal=PortalKind.LINKEDIN,
        pin_all_known=False,
    )
    assert only == frozenset({"www.linkedin.com", "linkedin.com"})


def test_host_pin_navigation_and_live_switch() -> None:
    pin = HostPin(frozenset({"127.0.0.1", "acme.test"}), live=False)
    assert pin.allows_url("http://127.0.0.1:8000/a")
    assert pin.allows_url("about:blank")
    assert not pin.allows_url("javascript:alert(1)")
    assert not pin.allows_url("file:///etc/passwd")
    assert not pin.allows_url("http://localhost:8000/a")
    with pytest.raises(LiveSitesDisabled):
        pin.check_navigation("https://jobs.acme.test/1")
    with pytest.raises(DomainNotAllowed):
        pin.check_navigation("https://evil.example/")
    with pytest.raises(DomainNotAllowed):
        pin.check_typing("https://evil.example/")
    live = HostPin(frozenset({"acme.test"}), live=True)
    live.check_navigation("https://jobs.acme.test/1")
    assert is_loopback_host("localhost")
    assert is_loopback_host("::1")
    assert not is_loopback_host("10.0.0.1")


# --------------------------------------------------------------------------- gate rules


def _facts(**kw: Any) -> ElementFacts:
    values: dict[str, Any] = {"tag": "button", "type": "button", "role": "button", "in_form": True}
    values.update(kw)
    return ElementFacts(**values)


def _kind(url: str, text: str, **kw: Any) -> WallKind | None:
    signal = detect_wall(url, text, **kw)
    return signal.kind if signal is not None else None


@pytest.mark.parametrize(
    ("facts", "review", "submit_like"),
    [
        (_facts(name="Submit application"), False, True),
        (_facts(name="Submit", in_form=False), False, True),
        (_facts(name="Apply", in_form=True), False, True),
        (_facts(name="Easy Apply", in_form=False), False, False),
        (_facts(name="Send verification code"), False, False),
        (_facts(name="Next"), False, False),
        (_facts(name="Next", type="submit"), False, False),
        (_facts(name="Continue", type="submit"), True, True),
        (_facts(name="Go", type="submit"), False, True),
        (_facts(tag="input", type="submit", name="Submit"), False, True),
        (_facts(tag="input", type="image", name="Go"), False, True),
        (_facts(name="Looks good"), True, True),
        (_facts(name="Edit"), True, False),
        (_facts(name="Back"), True, False),
        (_facts(tag="label", role="", name="Send it", label_for_submit=True), False, True),
        (_facts(tag="input", type="text", role="textbox", name="Name"), False, False),
        (
            _facts(tag="a", role="link", name="Apply now", in_form=False, href="https://x"),
            False,
            False,
        ),
        (_facts(name="Done", in_dialog=True, in_form=False), False, True),
    ],
)
def test_classify_control(facts: ElementFacts, review: bool, submit_like: bool) -> None:
    assert classify_control(facts, review_step=review).submit_like is submit_like


def test_strict_step_buttons() -> None:
    facts = _facts(name="Next", type="submit")
    verdict = classify_control(facts, review_step=False, allow_step_advance_submit=False)
    assert verdict.submit_like
    assert verdict.reason is VerdictReason.TYPE_SUBMIT
    assert classify_control(facts, review_step=False).reason is VerdictReason.STEP_ADVANCE


def test_review_step_detection() -> None:
    assert is_review_step(["Apply to Acme", "Review your application"])
    assert is_review_step(["Review"])
    assert not is_review_step(["Contact info", "Reviews from employees"])


# --------------------------------------------------------------------------- BF2


@pytest.mark.parametrize(
    ("url", "text", "portal", "found"),
    [
        ("https://jobs.lever.co/acme/1/thanks", "", PortalKind.LEVER, True),
        ("https://x.test/apply", "Thank you for applying! We will be in touch.", None, True),
        ("https://x.test/apply", "Your application was sent to Acme!", PortalKind.LINKEDIN, True),
        ("https://x.test/apply", "Application sent", PortalKind.LINKEDIN, True),
        ("https://x.test/apply", "We have received your application.", None, True),
        (
            "https://wd5.myworkdayjobs.com/x/jobTasks/completed/application",
            "",
            PortalKind.WORKDAY,
            True,
        ),
        (
            "https://x.test/apply",
            "Please complete the form to submit your application.",
            None,
            False,
        ),
        ("https://x.test/apply", "Thank you for your interest in Acme.", None, False),
        ("https://x.test/thanksgiving-sale", "", None, False),
    ],
)
def test_detect_confirmation(url: str, text: str, portal: PortalKind | None, found: bool) -> None:
    assert (detect_confirmation(url, text, portal=portal) is not None) is found


# --------------------------------------------------------------------------- walls


def test_walls() -> None:
    markers = PageMarkers(captcha_widget=True, widgets=("recaptcha",))
    assert _kind("https://x.test", "hi", markers=markers) is WallKind.CAPTCHA
    assert _kind("https://x.test", "Access denied", status=200) is WallKind.BOT_WALL
    assert _kind("https://x.test", "ok", status=429) is WallKind.BOT_WALL
    assert _kind("https://x.test", "Press and hold to confirm") is WallKind.CAPTCHA
    long_jd = "We value access denied stories. " + "Python " * 600
    assert detect_wall("https://x.test", long_jd) is None
    li = detect_wall("https://www.linkedin.com/checkpoint/challenge/x", "", linkedin=True)
    assert li is not None
    assert li.kind is WallKind.ACCOUNT_WARNING
    login = detect_wall("https://www.linkedin.com/login", "Sign in", linkedin=True)
    assert login is not None
    assert login.kind is WallKind.SIGN_IN
    with pytest.raises(Blocked) as info:
        raise_for_wall(detect_wall("https://x", "Access denied"), source="x")
    assert info.value.reason is ParkReason.BOT_WALL
    with pytest.raises(Parked) as parked:
        raise_for_wall(login, source="linkedin")
    assert parked.value.reason is ParkReason.SIGN_IN_REQUIRED
    with pytest.raises(AccountHealthWarning):
        raise_for_wall(li, source="linkedin")
    raise_for_wall(None, source="x")


def test_submission_interception_patterns() -> None:
    assert is_submission_request("POST", "https://boards.greenhouse.io/acme/jobs/1/applications")
    assert is_submission_request("POST", "https://jobs.lever.co/acme/0a1b/apply")
    assert is_submission_request(
        "POST",
        "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiSubmitSingleApplicationFormAction",
    )
    assert not is_submission_request("GET", "https://jobs.lever.co/acme/0a1b/apply")
    assert not is_submission_request("POST", "https://jobs.lever.co/acme/0a1b/upload-resume")
    extra = [re.compile(r"/tb/submit$")]
    assert is_submission_request("POST", "http://127.0.0.1/tb/submit", extra)


# --------------------------------------------------------------------------- forms, fields


def test_parse_greenhouse_fixture() -> None:
    html = (FIXTURES / "portals/greenhouse/apply.html").read_text()
    fields = parse_fields(html, scope="#application_form")
    keys = [f.key for f in fields]
    assert keys[:5] == ["first_name", "last_name", "email", "phone", "resume"]
    assert "linkedin_url" in keys
    assert "sponsorship" in keys
    assert "notice_period" in keys
    assert all("honeypot" not in f.name for f in fields)
    sponsor = next(f for f in fields if f.key == "sponsorship")
    assert sponsor.kind is FieldKind.SELECT
    assert sponsor.required
    assert [c.label for c in sponsor.options] == ["--", "Yes", "No"]
    resume = next(f for f in fields if f.key == "resume")
    assert resume.kind is FieldKind.FILE
    assert resume.selector == "css=#resume"


def test_parse_lever_radio_group() -> None:
    html = (FIXTURES / "portals/lever/apply.html").read_text()
    fields = parse_fields(html, scope="#application-form")
    radio = next(f for f in fields if f.kind is FieldKind.RADIO)
    assert radio.key == "work_authorization"
    assert radio.required
    assert [c.label for c in radio.options] == ["Yes", "No"]
    assert radio.options[0].selector.startswith("css=input[name=")
    assert find_button(html, re.compile("^submit application$", re.I)) == "css=#btn-submit"


@pytest.mark.parametrize(
    ("label", "key"),
    [
        ("First Name *", "first_name"),
        ("Phone country code", "phone_country_code"),
        ("Mobile phone number", "phone"),
        ("LinkedIn Profile", "linkedin_url"),
        ("Will you now or in the future require visa sponsorship?", "sponsorship"),
        ("Are you legally authorized to work in India?", "work_authorization"),
        ("Resume/CV", "resume"),
        ("Cover Letter", "cover_letter"),
        ("How many years of work experience do you have with Python?", "years_experience"),
        ("What is your favourite colour? (optional)", "what_is_your_favourite_colour"),
    ],
)
def test_question_keys(label: str, key: str) -> None:
    assert question_key(label) == key


def test_sensitive_and_id_upload_rules() -> None:
    assert sensitive_reason("Street address *") is ParkReason.SENSITIVE_FIELD
    assert sensitive_reason("Aadhaar number") is ParkReason.SENSITIVE_FIELD
    assert sensitive_reason("Reference's email") is ParkReason.SENSITIVE_FIELD
    assert sensitive_reason("Card number") is ParkReason.SCAM_SUSPECTED
    assert sensitive_reason("Current city") is None
    assert id_upload_reason("Upload a copy of your passport") is ParkReason.ID_UPLOAD_APPROVAL
    assert id_upload_reason("Resume") is None


def test_choice_matching() -> None:
    options = (
        Choice("Select", ""),
        Choice("Yes, I am authorized to work in this country", "1"),
        Choice("No, I need sponsorship", "0"),
    )
    assert match_choice(options, True) == options[1]
    assert match_choice(options, "No") == options[2]
    assert match_choice(options, "maybe") is None
    codes = (Choice("India (+91)", "IN"), Choice("United States (+1)", "US"))
    assert match_choice(codes, "IN") == codes[0]
    assert answer_text(4.0) == "4"
    assert answer_text(True) == "Yes"
    assert answer_text(["a", "b"]) == "a, b"
