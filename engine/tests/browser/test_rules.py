"""Pure rule tests, no browser: pinning, gate classification, BF2, walls, interception,
form parsing and the field vocabulary (ADR-0005, BF2, BF5, BF7, S7)."""

from __future__ import annotations

import dataclasses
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
    is_step_control,
    is_step_name,
)
from snoozehire.browser.confirm import ConfirmationTracker, detect_confirmation
from snoozehire.browser.hosts import (
    HostPin,
    LiveSitesDisabled,
    Tenant,
    host_matches,
    is_loopback_host,
    named_for,
    owner_name,
    path_pins_for_job,
    pins_for_job,
    same_owner,
    tenant_of,
)
from snoozehire.browser.interception import is_submission_request
from snoozehire.browser.services import PASSWORD_LENGTH, new_portal_password
from snoozehire.browser.walls import (
    FORM_CAPTCHA_PREFIX,
    PageMarkers,
    WallKind,
    detect_wall,
    raise_for_wall,
)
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
    # By default only the job's own portal is pinned: other multi-tenant ATS hosts are
    # not reachable from a link in untrusted JD or post text.
    assert {"careers.acme.test", "acme.test", "myworkdayjobs.com"} <= pins
    assert "lever.co" not in pins
    assert "smartrecruiters.com" not in pins
    assert "linkedin.com" not in pins
    everything = pins_for_job(
        apply_url="https://careers.acme.test/jobs/1",
        allowed_hosts=["acme.test"],
        portal=PortalKind.WORKDAY,
        pin_all_known=True,
    )
    assert {"myworkdayjobs.com", "lever.co", "smartrecruiters.com"} <= everything
    assert "linkedin.com" not in everything
    only = pins_for_job(
        apply_url="https://www.linkedin.com/jobs/view/1",
        allowed_hosts=[],
        portal=PortalKind.LINKEDIN,
        pin_all_known=False,
    )
    assert only == frozenset({"www.linkedin.com", "linkedin.com"})


def _pins(url: str, portal: PortalKind = PortalKind.UNKNOWN) -> HostPin:
    return HostPin(
        pins_for_job(apply_url=url, allowed_hosts=[], portal=portal),
        live=True,
        paths=path_pins_for_job(url),
    )


def test_a_google_forms_short_link_opens_only_the_forms_path() -> None:
    """Seen live: a forms.gle apply link moves to docs.google.com, which the job's pin
    refused, and the run was left on a blank page. Only Google's forms path is pinned,
    never the rest of docs.google.com (or its other hosts)."""
    pin = _pins("https://forms.gle/AbCdEf123")
    form = "https://docs.google.com/forms/d/e/1FAIpQLSe-example/viewform?usp=send_form"
    assert pin.allows_url(form)
    pin.check_typing(form)
    assert pin.allows_url("https://docs.google.com/forms/u/0/d/e/1FAIpQLSe-x/formResponse")
    for refused in (
        "https://docs.google.com/document/d/1x/edit",
        "https://docs.google.com/formsevil/d/1x/",
        "https://docs.google.com/forms/../document/d/1x/edit",
        "https://docs.google.com/forms/%2e%2e/document/d/1x/edit",
        "https://accounts.google.com/forms/",
        "https://evil.docs.google.com/forms/d/1x/viewform",
    ):
        assert not pin.allows_url(refused), refused
    with pytest.raises(DomainNotAllowed):
        pin.check_typing("https://docs.google.com/document/d/1x/edit")
    assert not pin.allows_host("docs.google.com")  # a bare host says nothing of a path
    # Any other job's pin is unchanged.
    assert not _pins("https://careers.acme.test/jobs/1").allows_url(form)
    offline = HostPin(frozenset({"forms.gle"}), paths=path_pins_for_job("https://forms.gle/x"))
    with pytest.raises(LiveSitesDisabled):
        offline.check_navigation(form)


def test_an_employers_own_domain_covers_its_sign_in_subdomain() -> None:
    """First live run (1 December 2026): an employer's Apply on www.example.jobs moved to
    passport.example.jobs to sign in, and the exact-host pin parked the job."""
    employer = _pins("https://www.example.jobs/en/jobs/3000001/sde-1")
    assert employer.allows_url("https://passport.example.jobs/sign-in")
    assert employer.allows_url("https://www.example.jobs/applicant/jobs/3000001/apply")
    assert not employer.allows_url("https://example.jobs.evil.example/sign-in")
    company = _pins("https://careers.acme.co.in/jobs/7")
    assert company.allows_url("https://login.acme.co.in/")
    assert not company.allows_url("https://other.co.in/")  # never widened to a suffix


@pytest.mark.parametrize(
    ("host", "company", "named"),
    [
        ("www.rubrik.com", "Rubrik", True),
        ("careers.rubrik.co.in", "Rubrik, Inc.", True),
        ("bwelcome.hr.bnpparibas", "BNP Paribas", True),  # its brand TLD
        ("csestudy247.com", "Barclays", False),  # a third-party blog post (seen live)
        ("rubrik.github.io", "Rubrik", False),  # anyone's page on a platform
        ("www.rubrik-careers.com", "Rubrik", False),
        ("www.rubrik.com", None, False),
    ],
)
def test_a_domain_named_for_the_employer(host: str, company: str | None, named: bool) -> None:
    assert named_for(host, company) is named


def test_the_employers_brand_tld_has_one_owner() -> None:
    """Seen live: BNP Paribas' careers page on group.bnpparibas sends Apply to
    bwelcome.hr.bnpparibas; the refused link was never recorded, so the job parked
    low_confidence instead of site_not_allowed."""
    apply_host = "group.bnpparibas"
    assert owner_name("bwelcome.hr.bnpparibas", apply_host, "BNP Paribas") == "bnpparibas"
    assert same_owner("bwelcome.hr.bnpparibas", apply_host, "BNP Paribas")
    assert not same_owner("bwelcome.hr.bnpparibas", apply_host)  # no company: no brand
    assert not same_owner("bwelcome.hr.bnpparibas", apply_host, "Globex")
    assert not same_owner("login.other.app", "careers.acme.app", "Acme")  # an open TLD
    assert owner_name("login.example.dev", "www.example.jobs") == "example"


@pytest.mark.parametrize(
    ("apply_url", "sibling"),
    [
        # Multi-tenant ATS hosts: another subdomain is another company (tenant_of scopes).
        (
            "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/1",
            "https://evil.wd5.myworkdayjobs.com/",
        ),
        ("https://acme.icims.com/jobs/1/job", "https://evil.icims.com/"),
        # Platforms hosting anyone's pages: the exact host stays the pin.
        ("https://docs.google.com/forms/d/x/viewform", "https://accounts.google.com/"),
        ("https://acme.github.io/careers/", "https://evil.github.io/"),
    ],
)
def test_shared_domains_are_not_widened(apply_url: str, sibling: str) -> None:
    pin = _pins(apply_url)
    assert pin.allows_url(apply_url)
    assert not pin.allows_url(sibling)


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
        # Anchors styled as Submit (Taleo, iCIMS, custom portals): same-document hrefs
        # and links inside a form are controls, not navigation.
        (_facts(tag="a", role="link", name="Submit application", raw_href="#"), False, True),
        (
            _facts(tag="a", role="link", name="Submit application", raw_href="", in_form=False),
            False,
            True,
        ),
        (_facts(tag="a", role="link", name="Send", raw_href="javascript:void(0)"), False, True),
        (_facts(tag="a", role="link", name="Apply", href="https://x/apply"), False, True),
        (
            _facts(tag="a", role="button", name="Finish", href="https://x/done", in_form=False),
            False,
            False,
        ),
        (_facts(tag="a", role="button", name="Finish", href="https://x/done"), False, True),
        (
            _facts(tag="div", role="", type="", name="Submit application", scripted=True),
            False,
            True,
        ),
        (_facts(tag="div", role="", type="", name="Submit application"), False, False),
        # Value controls hold a value even when scripted (seen live: a declaration box).
        (
            _facts(
                tag="input",
                type="checkbox",
                role="checkbox",
                name="I hereby confirm that all information is true",
                scripted=True,
            ),
            True,
            False,
        ),
        (_facts(tag="div", type="", role="checkbox", name="Confirm", scripted=True), True, False),
        (_facts(tag="select", type="", role="combobox", name="Apply for role"), False, False),
        (_facts(tag="input", type="submit", role="button", name="Confirm"), False, True),
        # Naukri's Apply: out of any form, gated by its id on naukri.com only.
        (
            _facts(
                in_form=False,
                name="Apply",
                dom_id="apply-button",
                frame_url="https://www.naukri.com/job-listings-x-1",
            ),
            False,
            True,
        ),
        (
            _facts(
                in_form=False,
                name="Apply on company site",
                dom_id="company-site-button",
                frame_url="https://www.naukri.com/job-listings-x-1",
            ),
            False,
            False,
        ),
        (
            _facts(
                in_form=False,
                name="Apply",
                dom_id="apply-button",
                frame_url="https://naukri.com.example.org/job",
            ),
            False,
            False,
        ),
        (_facts(tag="a", role="link", name="Next", raw_href="#"), True, True),
        (_facts(tag="a", role="link", name="Next", raw_href="#"), False, False),
        (
            _facts(tag="a", role="link", name="Read more", raw_href="#", in_form=False),
            False,
            False,
        ),
    ],
)
def test_classify_control(facts: ElementFacts, review: bool, submit_like: bool) -> None:
    assert classify_control(facts, review_step=review).submit_like is submit_like


def test_containers_and_step_names() -> None:
    for role, tag in (
        ("form", "form"),
        ("heading", "h2"),
        ("group", "fieldset"),
        ("dialog", "div"),
    ):
        assert _facts(tag=tag, role=role, type="").is_container
    assert not _facts().is_container
    assert not _facts(tag="form", role="form", type="", scripted=True).is_button_like
    for name in ("Next", "Continue \u2192", "Save and continue", "Verify code", "Verify"):
        assert is_step_name(name), name
    for name in (
        "Go",
        "Submit application",
        "I agree to the terms",
        "Looks good",
        "Back",
        "Edit",
        "Upload",
        "Resend code",
        "Verify email and submit application",
    ):
        assert not is_step_name(name), name


_SUBMIT_IN_DISGUISE = (
    "Verify email and submit application",
    "Submit application & send code",
    "Confirm phone number and apply",
    "Send application again",
)
"""Names that mention a code, an email or a phone but still submit (round-2 finding)."""
_POSTS_THE_FORM = ("Upload", "Edit", "Change", "Back", "Resend code", "Attach")
"""Not submit names, but a ``type=submit`` control with them posts the form."""


@pytest.mark.parametrize("name", _SUBMIT_IN_DISGUISE)
@pytest.mark.parametrize(
    "facts",
    [
        _facts(type="submit"),
        _facts(tag="input", type="submit", role="button"),
        _facts(tag="div", type="", role="button"),
        _facts(tag="div", type="", role="button", in_form=False, in_dialog=True),
    ],
    ids=["button-submit", "input-submit", "div-role-button", "div-in-dialog"],
)
def test_a_submit_verb_wins_over_the_code_exemption(name: str, facts: ElementFacts) -> None:
    facts = dataclasses.replace(facts, name=name)
    verdict = classify_control(facts, review_step=False)
    assert verdict.submit_like, (name, facts, verdict)
    assert verdict.reason is VerdictReason.SUBMIT_NAME


@pytest.mark.parametrize("name", _POSTS_THE_FORM)
def test_only_forward_step_names_get_the_step_advance_relaxation(name: str) -> None:
    verdict = classify_control(_facts(name=name, type="submit"), review_step=False)
    assert verdict.submit_like, (name, verdict)
    assert verdict.reason is VerdictReason.TYPE_SUBMIT
    # As a plain type=button control they post nothing by themselves: ordinary.
    plain = classify_control(_facts(name=name, type="button"), review_step=False)
    assert not plain.submit_like, (name, plain)


@pytest.mark.parametrize("name", ["Resend code", "Send me a code", "Verify code", "Apply filters"])
def test_code_phrases_alone_stay_exempt(name: str) -> None:
    assert not classify_control(_facts(name=name), review_step=False).submit_like


def test_strict_step_buttons() -> None:
    facts = _facts(name="Next", type="submit")
    verdict = classify_control(facts, review_step=False, allow_step_advance_submit=False)
    assert verdict.submit_like
    assert verdict.reason is VerdictReason.TYPE_SUBMIT
    assert classify_control(facts, review_step=False).reason is VerdictReason.STEP_ADVANCE


@pytest.mark.parametrize(
    "name", ["Create Account", "Create an account", "Register", "Sign up", "Sign in", "Log in"]
)
def test_an_account_forms_own_button_is_a_step(name: str) -> None:
    """Seen live: SuccessFactors' "Create Account" (type=submit, in a form with "Choose
    password" and "Retype password") was taken for the application's Submit, so the
    run pressed it with submit_application and parked as an unconfirmed submit."""
    account = _facts(name=name, type="submit", password_fields=2)
    assert classify_control(account, review_step=False).reason is VerdictReason.STEP_ADVANCE
    assert is_step_control(account)
    # On a review step or with the strict rule: Submit.
    for facts, review, strict in ((account, True, False), (account, False, True)):
        verdict = classify_control(facts, review_step=review, allow_step_advance_submit=not strict)
        assert verdict.submit_like, (facts, review, strict)


@pytest.mark.parametrize("name", ["Create Account", "Register", "Sign up"])
def test_making_an_account_needs_a_password_field_to_count_as_a_step(name: str) -> None:
    facts = _facts(name=name, type="submit", password_fields=0)
    assert classify_control(facts, review_step=False).submit_like


@pytest.mark.parametrize("name", ["Sign In", "Log in", "Login"])
def test_signing_in_is_a_step_in_any_form(name: str) -> None:
    """Seen live: a SuccessFactors "Sign In" (type=submit) in a form without a password
    field was refused, and the run gave up on signing in."""
    facts = _facts(name=name, type="submit", password_fields=0)
    assert classify_control(facts, review_step=False).reason is VerdictReason.STEP_ADVANCE
    assert classify_control(facts, review_step=True).submit_like  # never on a review step


@pytest.mark.parametrize(
    "name", ["Create account and apply", "Register and submit", "Sign in and submit application"]
)
def test_an_account_button_that_also_applies_stays_submit(name: str) -> None:
    facts = _facts(name=name, type="submit", password_fields=2)
    assert classify_control(facts, review_step=False).submit_like
    assert not is_step_control(facts)


def test_generated_portal_passwords_fit_common_site_rules() -> None:
    """Seen live: SuccessFactors refused the old 27-character password (at most 18)."""
    made = {new_portal_password() for _ in range(200)}
    assert len(made) == 200
    for password in made:
        assert len(password) == PASSWORD_LENGTH <= 18
        assert any(c.isupper() for c in password)
        assert any(c.islower() for c in password)
        assert any(c.isdigit() for c in password)
        assert "!" in password
        assert password.isascii()
        assert " " not in password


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
        # FAQ wording is a condition, not a confirmation.
        (
            "https://x.test/apply",
            "Once your application is submitted, we will email you.",
            None,
            False,
        ),
        ("https://x.test/apply", "When your application has been received, we reply.", None, False),
        ("https://x.test/apply", "If your application was sent twice, tell us.", None, False),
    ],
)
def test_detect_confirmation(url: str, text: str, portal: PortalKind | None, found: bool) -> None:
    assert (detect_confirmation(url, text, portal=portal) is not None) is found


def test_confirmation_tracker_reports_only_new_signals() -> None:
    footer = "Apply now\nThanks for applying! Questions go to the team.\n"
    tracker = ConfirmationTracker()
    tracker.absorb([("https://x.test/jobs/1?applied=1", "Experience\n" + footer)])
    assert tracker.baseline
    # The same footer on the next step, and the same URL, are not new.
    assert tracker.new([("https://x.test/jobs/1?applied=1", "Questions\n" + footer)]) is None
    # A confirmation page is: new text, and a new confirmation URL.
    page = "Thank you for applying!\nYour application has been submitted.\n" + footer
    found = tracker.new([("https://x.test/jobs/1/step2", page)])
    assert found is not None
    assert found.text is not None
    assert "submitted" in found.text.lower() or "thank you" in found.text.lower()
    url_only = tracker.new([("https://x.test/jobs/1/thanks", "Questions\n" + footer)])
    assert url_only is not None
    assert url_only.url == "https://x.test/jobs/1/thanks"
    # check() remembers what it saw.
    assert tracker.check([("https://x.test/jobs/1/thanks", "Questions\n" + footer)]) is not None
    assert tracker.check([("https://x.test/jobs/1/thanks", "Questions\n" + footer)]) is None
    # A confirmation inside an iframe document counts too.
    frame = ("https://boards.example.test/embed/confirmation", "Application received")
    assert tracker.new([("https://x.test/jobs/1", footer), frame]) is not None


@pytest.mark.parametrize(
    ("url", "tenant"),
    [
        ("https://jobs.lever.co/acme/0a1b/apply", Tenant("lever", "acme")),
        ("https://jobs.lever.co/Attacker/0a1b", Tenant("lever", "attacker")),
        ("https://boards.greenhouse.io/acme/jobs/1", Tenant("greenhouse", "acme")),
        ("https://job-boards.greenhouse.io/acme/jobs/1", Tenant("greenhouse", "acme")),
        (
            "https://boards.greenhouse.io/embed/job_app?for=acme&token=1",
            Tenant("greenhouse", "acme"),
        ),
        ("https://jobs.ashbyhq.com/acme/1234/application", Tenant("ashby", "acme")),
        ("https://jobs.ashbyhq.com/api/non-user-graphql", None),
        ("https://jobs.smartrecruiters.com/Acme/123-x", Tenant("smartrecruiters", "acme")),
        (
            "https://jobs.smartrecruiters.com/oneclick-ui/company/Acme/publication/u",
            Tenant("smartrecruiters", "acme"),
        ),
        ("https://apply.workable.com/acme/j/ABC123/", Tenant("workable", "acme")),
        ("https://acme.wd5.myworkdayjobs.com/en-US/careers", Tenant("workday", "acme")),
        ("https://wd3.myworkdaysite.com/recruiting/acme/careers", Tenant("workday", "acme")),
        ("https://careers-acme.icims.com/jobs/1", Tenant("icims", "careers-acme")),
        ("https://careers.acme.test/jobs/1", None),
        ("https://www.linkedin.com/jobs/view/1", None),
    ],
)
def test_tenant_of(url: str, tenant: Tenant | None) -> None:
    assert tenant_of(url) == tenant


def test_tenant_of_extra_hosts() -> None:
    extra = {"127.0.0.1": "acme-ats"}
    assert tenant_of("http://127.0.0.1:8000/pages/form.html", extra) == Tenant("acme-ats", "pages")
    assert tenant_of("http://127.0.0.1:8000/pages/form.html") is None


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


def test_a_captcha_on_a_sign_in_form_is_told_apart() -> None:
    """A CAPTCHA on a sign-in or create-account form shows to every visitor, so the
    engine skips the job rather than rest and retry (requirements §12, 20 Dec 2026)."""
    login_widget = PageMarkers(captcha_widget=True, widgets=("recruitment_login_recaptcha",))
    password_page = PageMarkers(captcha_widget=True, widgets=("recaptcha",), password_field=True)
    text_only = PageMarkers(password_field=True)
    for markers, text in (
        (login_widget, "Sign in"),
        (password_page, "Sign in"),
        (text_only, "Captcha"),
    ):
        signal = detect_wall("https://x.test/login", text, markers=markers)
        assert signal is not None
        assert signal.kind is WallKind.CAPTCHA
        assert signal.on_form
        with pytest.raises(Blocked) as info:
            raise_for_wall(signal, source="x")
        assert info.value.reason is ParkReason.CAPTCHA
        assert info.value.detail.startswith(FORM_CAPTCHA_PREFIX)
        assert "solve" not in (info.value.action or "")
    # A challenge on an ordinary page (no password field, no sign-in widget) is not.
    mid_form = PageMarkers(captcha_widget=True, widgets=("iCIMS_chrome", "hCaptcha-attribution"))
    signal = detect_wall("https://x.test/apply", "Apply", markers=mid_form)
    assert signal is not None
    assert not signal.on_form
    with pytest.raises(Blocked) as info:
        raise_for_wall(signal, source="x")
    assert not info.value.detail.startswith(FORM_CAPTCHA_PREFIX)
    assert "solve" not in (info.value.action or "")


def test_submission_interception_patterns() -> None:
    assert is_submission_request("POST", "https://boards.greenhouse.io/acme/jobs/1/applications")
    assert is_submission_request("POST", "https://jobs.lever.co/acme/0a1b/apply")
    assert is_submission_request(
        "POST",
        "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiSubmitSingleApplicationFormAction",
    )
    assert not is_submission_request("GET", "https://jobs.lever.co/acme/0a1b/apply")
    assert not is_submission_request("POST", "https://jobs.lever.co/acme/0a1b/upload-resume")
    naukri = (
        "https://www.naukri.com/cloudgateway-workflow/workflow-services/apply-workflow/v1/apply"
    )
    assert is_submission_request("POST", naukri)
    assert not is_submission_request("POST", "https://www.naukri.com/jobapi/v3/search?k=x")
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


def test_a_long_country_list_keeps_every_option_for_the_answer() -> None:
    """Seen live on LinkedIn Easy Apply: "India (+91)" sits past the 60th option of the
    phone country code list; a question cut at 60 options could never be answered."""
    countries = [f"Country {i} (+{i})" for i in range(1, 200)]
    countries.insert(120, "India (+91)")
    options = "".join(f"<option>{c}</option>" for c in ["", *countries])
    html = (
        '<form id="f"><label for="cc">Phone country code</label>'
        f'<select id="cc" required>{options}</select></form>'
    )
    (field,) = parse_fields(html, scope="#f")
    question = field.question()
    assert "India (+91)" in question.options
    assert len(question.options) == len(countries)


LINKEDIN_2026_RADIO = """<div role="dialog"><div>
<p>Are you comfortable working from our Globex office in Pune, 5 days a week?*</p>
<div><div><div>
  <input aria-label="Are you comfortable working from our Globex office in Pune, 5 days a week?"
         id="_r_a0_" name="radio-group-_r_9u_" type="radio"/>
  <label for="_r_a0_"></label></div><div><p>Yes</p></div></div></div>
<div><div><div>
  <input aria-label="Are you comfortable working from our Globex office in Pune, 5 days a week?"
         id="_r_a2_" name="radio-group-_r_9u_" type="radio"/>
  <label for="_r_a2_"></label></div><div><p>No</p></div></div></div>
</div></div>"""


def test_a_radio_group_labelled_only_by_aria_label_reads_its_question_and_options() -> None:
    """Seen live (LinkedIn, 2026): each radio's aria-label is the question, its <label>
    is empty and "Yes"/"No" sit next to it. The group's name was taken as the question
    and the question as each option, so the question could never be answered."""
    (field,) = parse_fields(LINKEDIN_2026_RADIO, scope="div[role=dialog]")
    assert field.kind is FieldKind.RADIO
    assert field.label.startswith("Are you comfortable working from our Globex office")
    assert [c.label for c in field.options] == ["Yes", "No"]
    assert field.required  # shown with an asterisk


def test_a_normal_radio_group_is_read_as_before() -> None:
    html = """<form id="f"><fieldset><legend>Willing to relocate?</legend>
    <input type="radio" id="y" name="reloc" value="yes"><label for="y">Yes</label>
    <input type="radio" id="n" name="reloc" value="no"><label for="n">No</label>
    </fieldset></form>"""
    (field,) = parse_fields(html, scope="#f")
    assert field.label == "Willing to relocate?"
    assert [c.label for c in field.options] == ["Yes", "No"]
    assert not field.required


@pytest.mark.parametrize(
    "name", ["Apply Manually", "Autofill with Resume", "Use My Last Application"]
)
def test_a_choice_that_only_opens_the_form_is_not_a_submit(name: str) -> None:
    """Seen live: Workday's "Start Your Application" dialog; "Apply Manually" was refused
    as a Submit and the form never opened. Outside a form, the whole name only."""
    in_dialog = _facts(name=name, in_form=False, in_dialog=True)
    assert not classify_control(in_dialog, review_step=False).submit_like
    # Inside a form (where "apply" is a submit word), or with more words, it is gated.
    in_form = classify_control(_facts(name=name, in_dialog=True), review_step=False)
    assert in_form.submit_like is ("apply" in name.lower())
    longer = _facts(name=f"{name} and submit", in_form=False, in_dialog=True)
    assert classify_control(longer, review_step=False).submit_like
    plain_apply = _facts(name="Apply", in_form=False, in_dialog=True)
    assert classify_control(plain_apply, review_step=False).submit_like


# --- account-step exception (is_account_submit), approved by the member 2026-12-05 ---

_WORKDAY_OVERLAY = ElementFacts(
    tag="div",
    role="button",
    name="Submit",
    scripted=True,
    account_button_id="signInSubmitButton",
    account_button_text="Sign In",
    scope_passwords=1,
    scope_identity_fields=1,
    scope_other_fields=0,
)


def test_workday_submit_overlay_on_a_sign_in_panel_is_an_account_step() -> None:
    verdict = classify_control(_WORKDAY_OVERLAY, review_step=False)
    assert verdict.submit_like is False
    assert verdict.reason is VerdictReason.ACCOUNT_STEP
    create = dataclasses.replace(
        _WORKDAY_OVERLAY, account_button_id="createAccountSubmitButton", scope_passwords=2
    )
    assert classify_control(create, review_step=False).submit_like is False


@pytest.mark.parametrize(
    "change",
    [
        {"scope_other_fields": 1},  # an application question beside the password
        {"scope_other_fields": -1},  # unknown scope
        {"scope_passwords": 0},  # no password: not a sign-in panel
        {"scope_passwords": 3},
        {"scope_identity_fields": 2},  # name, phone... an application form
        {"account_button_id": "", "account_button_text": "Submit"},  # covers a plain Submit
        {"account_button_id": "bottom-navigation-next-button", "account_button_text": "Next"},
        {"name": "Submit application"},
        {"name": "Submit and apply"},
    ],
)
def test_submit_outside_a_pure_account_panel_stays_submit_like(change: dict[str, Any]) -> None:
    facts = dataclasses.replace(_WORKDAY_OVERLAY, **change)
    assert classify_control(facts, review_step=False).submit_like is True


def test_account_exception_never_applies_on_a_review_step_or_when_disabled() -> None:
    assert classify_control(_WORKDAY_OVERLAY, review_step=True).submit_like is True
    off = classify_control(_WORKDAY_OVERLAY, review_step=False, allow_step_advance_submit=False)
    assert off.submit_like is True


def test_application_form_type_submit_is_still_refused() -> None:
    facts = ElementFacts(
        tag="button",
        type="submit",
        name="Submit",
        in_form=True,
        account_button_text="Submit",
        scope_passwords=0,
        scope_identity_fields=4,
        scope_other_fields=3,
    )
    assert classify_control(facts, review_step=False).submit_like is True
