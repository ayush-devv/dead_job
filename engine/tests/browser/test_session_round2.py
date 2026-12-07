"""Gate hardening, review round 2 (ADR-0005, R1, S3, H4, H6, BF2, A8, QA1).

* submit names in disguise ("Verify email and submit application") are refused, in a
  real run and in a dry run, and nothing is posted;
* a service worker's requests and a popup's first navigation have no frame: the gate
  treats them as its own and fails closed;
* a redirect from a pinned URL to an unpinned host is left at once, and a confirmation
  on that page is never trusted;
* the BF2 backstop always records the unplanned submit, even when the key cannot be
  consumed, and charges the company cap with the raw (non-Latin) company name;
* a model run's typed values, options and ticks must be traced to a known value.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import cast

import pytest
from playwright.async_api import BrowserContext, Frame
from playwright.async_api import Error as PlaywrightError

from snoozehire.browser.session import GatedSession
from snoozehire.browser.settings import BrowserMode
from snoozehire.browser.values import KnownValues
from snoozehire.contracts.adapters import ApplyStatus
from snoozehire.contracts.errors import AdapterError, Blocked, DomainNotAllowed, GateRefusalCode
from snoozehire.contracts.jobs import ParkReason
from snoozehire.contracts.policy import BudgetKind, IdempotencyKey, SideEffectRequest
from snoozehire.contracts.resume import ContactInfo
from snoozehire.contracts.tools import (
    ActAction,
    ActInput,
    FillOtpInput,
    FillOtpStatus,
    ObserveInput,
)
from tests.browser.conftest import Harness, browser_settings
from tests.browser.helpers import MEMBER, OTP_CODE, make_job
from tests.contracts.fakes import InMemoryPolicy

pytestmark = pytest.mark.slow

KEY = IdempotencyKey.for_submit(MEMBER, "opp-1").value


def _click(target: str) -> ActInput:
    return ActInput(target=target, action=ActAction.CLICK)


# --------------------------------------------------------------------------- submit names


@pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry-run"])
@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ("css=#b1", "submit_name"),
        ("css=#b2", "submit_name"),
        ("css=#b3", "submit_name"),
        ("css=#b4", "submit_name"),
        ("css=#b5", "type_submit"),
        ("css=#b6", "type_submit"),
        ("css=#b7", "type_submit"),
        ("css=#d1", "submit_name"),
        ("css=#d3", "submit_name"),
        ("css=#d4", "submit_name"),
    ],
)
async def test_disguised_submit_controls_are_refused(
    harness: Harness, target: str, reason: str, dry_run: bool
) -> None:
    harness.site.state.post_routes["/disguised-submit"] = "/pages/thanks.html"
    session = await harness.open("pages/disguised_submit.html", dry_run=dry_run)
    out = await session.act(_click(target))
    assert out.refused is GateRefusalCode.SUBMIT_LIKE_CONTROL, out
    assert reason in out.detail
    assert harness.site.state.posts("/disguised-submit") == []
    assert session.submit_status is None
    assert KEY not in harness.policy.keys


# --------------------------------------------------------------------------- frameless requests


@pytest.fixture
async def sw_context(browser_context: BrowserContext) -> AsyncIterator[BrowserContext]:
    """A context that allows service workers, like a worker browser's own context in CDP
    mode (the runtime blocks them in the contexts it creates)."""
    browser = browser_context.browser
    assert browser is not None
    context = await browser.new_context()
    yield context
    await context.close()


async def _sw_session(
    harness: Harness, context: BrowserContext, *, dry_run: bool, **settings: object
) -> GatedSession:
    url = harness.site.url("pages/sw.html")
    job = make_job(url, harness.tmp, dry_run=dry_run)
    session = await GatedSession.open(context, job, harness.deps(browser_settings(**settings)))
    harness.sessions.append(session)
    await session.goto(url)
    await session.page.wait_for_function("document.getElementById('state').textContent === 'ready'")
    return session


async def test_a_service_worker_post_is_blocked_in_a_dry_run(
    harness: Harness, sw_context: BrowserContext
) -> None:
    session = await _sw_session(harness, sw_context, dry_run=True)
    await session.page.evaluate("swSend('/sw-dry')")
    await asyncio.sleep(1.0)
    # The worker's POST has no frame: the gate owns it and the dry run blocks it (H4).
    assert harness.site.state.posts("/sw-dry") == []


async def test_a_service_worker_cannot_reach_a_submission_endpoint_while_the_gate_is_closed(
    harness: Harness, sw_context: BrowserContext
) -> None:
    session = await _sw_session(
        harness, sw_context, dry_run=False, extra_submission_endpoints=[r"/sw-submit$"]
    )
    await session.page.evaluate("swSend('/sw-submit')")
    await session.page.evaluate("swSend('/sw-other')")
    await asyncio.sleep(1.0)
    assert harness.site.state.posts("/sw-submit") == []
    # Ordinary worker traffic of a real run still flows (only the gate's rules apply).
    assert len(harness.site.state.posts("/sw-other")) == 1


async def test_cdp_mode_pages_bypass_service_workers(
    harness: Harness, sw_context: BrowserContext
) -> None:
    session = await _sw_session(harness, sw_context, dry_run=False, mode=BrowserMode.CDP)
    await session.page.reload()
    controlled = await session.page.evaluate("!!navigator.serviceWorker.controller")
    body = await session.page.evaluate("fetch('/pages/probe-sw').then((r) => r.text())")
    assert controlled is False
    assert body != "from-sw"  # the page's own request went to the network, through the gate


@pytest.mark.parametrize("button", ["css=#partner", "css=#partner-noopener"])
async def test_a_popup_to_an_unpinned_host_never_loads(harness: Harness, button: str) -> None:
    session = await harness.open("pages/popup.html")
    out = await session.act(_click(button))
    await asyncio.sleep(0.5)
    assert out.refused is GateRefusalCode.OFF_DOMAIN_NAVIGATION or not out.navigated, out
    with harness.site.state.lock:
        evil = [h for h in harness.site.state.hits if h.path == "/pages/evil.html"]
    assert evil == []  # its first navigation was aborted: no page, no script ran
    assert "popup.html" in session.page.url


# --------------------------------------------------------------------------- redirects


async def test_a_redirect_off_the_pin_is_left_and_never_trusted(harness: Harness) -> None:
    harness.site.state.redirects["/redir/away"] = "http://localhost:{port}/pages/thanks.html"
    session = await harness.open("pages/redirect_link.html")
    out = await session.act(_click("css=#out"))
    assert out.refused is GateRefusalCode.OFF_DOMAIN_NAVIGATION, out
    assert "localhost" in out.detail
    assert not out.submitted_unplanned
    assert session.page.url == "about:blank"
    # "Thank you for applying!" on the unpinned page is not a confirmation (BF2, S3).
    assert session.submit_status is None
    assert KEY not in harness.policy.keys
    assert all(call[0] != "submitted_unplanned" for call in harness.events.calls)
    snapshot = await session.observe(ObserveInput())
    assert snapshot.nodes == []
    assert "localhost" not in snapshot.url
    # The browser's own record of the refused host (the site_not_allowed park, ADR-0005).
    assert session.refused_hosts == ["localhost"]


async def test_goto_a_pinned_url_that_redirects_elsewhere_is_refused(harness: Harness) -> None:
    harness.site.state.redirects["/redir/away"] = "http://localhost:{port}/pages/thanks.html"
    session = await harness.open("pages/form.html")
    with pytest.raises(DomainNotAllowed):
        await session.goto(harness.site.url("redir/away"))
    assert session.page.url == "about:blank"
    assert "Thank you" not in await session.html()
    assert session.submit_status is None


async def test_a_redirect_within_the_pin_is_fine(harness: Harness) -> None:
    harness.site.state.redirects["/redir/home"] = "http://127.0.0.1:{port}/pages/form.html"
    session = await harness.open("pages/redirect_link.html")
    await session.goto(harness.site.url("redir/home"))
    assert session.page.url.endswith("/pages/form.html")


# --------------------------------------------------------------------------- BF2 backstop


class _BrokenPolicy(InMemoryPolicy):
    """``record_performed`` fails like a locked database would."""

    async def record_performed(self, request: SideEffectRequest) -> bool:
        del request
        msg = "database is locked"
        raise RuntimeError(msg)


async def test_the_backstop_records_the_submit_even_when_the_key_cannot_be_consumed(
    harness: Harness,
) -> None:
    deps = harness.deps(policy=_BrokenPolicy())
    session = await harness.open("pages/hidden_submit.html", deps=deps)
    out = await session.act(_click("css=#sneaky-next"))
    assert out.submitted_unplanned, out
    assert session.submit_status is ApplyStatus.SUBMITTED_UNPLANNED
    # The lifecycle event is the durable record: the job can never be filled again (R1).
    assert [c[0] for c in harness.events.calls] == ["submitted_unplanned"]


@pytest.mark.parametrize("company", ["株式会社メルカリ", "-"])
async def test_the_company_cap_is_charged_with_the_raw_company_name(
    harness: Harness, company: str
) -> None:
    session = await harness.open("pages/hidden_submit.html", company=company)
    out = await session.act(_click("css=#sneaky-next"))
    assert out.submitted_unplanned, out
    assert harness.policy.keys[KEY] is not None
    (performed,) = harness.policy.performed
    subjects = {c.kind: c.subject for c in performed.charges}
    assert subjects[BudgetKind.ACTIVE_APPLICATIONS_PER_COMPANY] == company


# --------------------------------------------------------------------------- QA1 provenance


def _known() -> KnownValues:
    known = KnownValues()
    known.add_contact(
        ContactInfo(full_name="Asha Test", email="asha.test@example.com", phone="+1-555-0100")
    )
    known.add_answer("Years of experience", 4.0)
    return known


async def test_untraced_values_are_refused_when_answers_must_be_traced(
    harness: Harness,
) -> None:
    session = await harness.open("pages/hidden_submit.html")
    session.require_traced_answers(_known())
    invented = await session.act(ActInput(target="css=#years", action=ActAction.TYPE, value="5"))
    assert invented.refused is GateRefusalCode.UNTRACED_ANSWER, invented
    assert "lookup_answer" in invented.detail
    assert session.untraced_fields == ["Years of experience"]
    traced = await session.act(ActInput(target="css=#years", action=ActAction.TYPE, value="4"))
    assert traced.ok, traced
    assert await session.page.input_value("#years") == "4"


async def test_tier1_sessions_do_not_trace_answers(harness: Harness) -> None:
    session = await harness.open("pages/hidden_submit.html")
    out = await session.act(ActInput(target="css=#years", action=ActAction.TYPE, value="5"))
    assert out.ok, out


def test_known_values_matching_rules() -> None:
    known = _known()
    known.add_answer("Are you authorized to work in India?", True)
    known.add_answer("Notice period", "30 days")
    known.add_answer("Country", "India")
    assert known.traces_text("Asha")
    assert known.traces_text("asha.test@example.com")
    assert known.traces_text("555-0100 ")  # the same phone without its country prefix
    assert known.traces_text("4")
    assert known.traces_text("")
    assert not known.traces_text("5")
    assert not known.traces_text("3")  # not a sub-span of "30 days"
    assert not known.traces_text("I love Acme because of its culture")
    assert known.traces_option("Yes, I am authorised")
    assert known.traces_option("India (+91)")
    assert known.traces_option("4 years")
    assert not known.traces_option("40+ years")
    assert not known.traces_option("Kubernetes")
    assert known.traces_checkbox("I agree to the privacy policy")
    assert known.traces_checkbox("Are you authorized to work in India?")
    assert not known.traces_checkbox("I have 5 years of Kubernetes experience")


def test_name_parts_and_the_country_code_only_match_a_whole_typed_value() -> None:
    known = KnownValues()
    known.add_contact(
        ContactInfo(
            full_name="Will Test",
            email="will.test@example.com",
            phone="+1-555-0101",
            city="Pune",
            country="IN",
        )
    )
    assert known.traces_text("Will")
    assert known.traces_text("Test")
    assert known.traces_text("IN")
    assert known.traces_text("Will Test")
    assert known.traces_option("Pune, Maharashtra")
    # As words inside an option or a box label they would trace anything.
    assert not known.traces_checkbox("I have 5 years of experience in Kubernetes")
    assert not known.traces_option("I will relocate within 2 weeks")
    assert not known.traces_option("Test automation lead")


# --------------------------------------------------------------------------- OTP targets


@pytest.mark.parametrize("target", ["css=#q1", "css=#q2", "css=#q3", "css=#q5", "css=#q6"])
async def test_an_emailed_code_never_goes_into_a_question_field(
    harness: Harness, target: str
) -> None:
    """B4/SEC1: an employer's free-text question ("enter the code we emailed you") never
    receives a code, and no mail is even read for it."""
    session = await harness.open("pages/otp_question.html")
    out = await session.fill_otp(FillOtpInput(target=target))
    assert out.status is FillOtpStatus.REFUSED, out
    assert harness.mail.requests == []
    assert OTP_CODE not in await session.html()


async def test_a_short_numeric_code_box_takes_the_code(harness: Harness) -> None:
    session = await harness.open("pages/otp_question.html")
    out = await session.fill_otp(FillOtpInput(target="css=#q4"))
    assert out.status is FillOtpStatus.FILLED, out
    assert await session.page.input_value("#q4") == OTP_CODE


async def test_a_placeholder_only_number_box_takes_the_code(harness: Harness) -> None:
    """Seen live (TurboHire): ``<input type=number placeholder="Enter the 6 digit code
    sent to your Email Id">``, no id, no name, no maxlength, no one-time-code hint."""
    session = await harness.open("pages/otp_placeholder.html")
    out = await session.fill_otp(FillOtpInput(target="css=input[type=number]:not([id])"))
    assert out.status is FillOtpStatus.FILLED, out
    box = "input[type=number]:not([id])"
    assert await session.page.input_value(box) == OTP_CODE
    assert harness.mail.requests[0].sender_names == []  # not a job-platform tenant
    # Blanked in screenshots and kept out of what the model and the evidence see.
    assert await session.page.get_attribute(box, "data-snoozehire-mask") == ""
    assert OTP_CODE not in (await session.observe(ObserveInput())).model_dump_json()
    assert all(OTP_CODE not in repr(e) for e in session.trace)


@pytest.mark.parametrize("target", ["css=#phone", "css=#mobile", "css=#pw"])
async def test_a_phone_or_password_field_never_takes_a_code(harness: Harness, target: str) -> None:
    session = await harness.open("pages/otp_placeholder.html")
    out = await session.fill_otp(FillOtpInput(target=target))
    assert out.status is FillOtpStatus.REFUSED, out
    assert harness.mail.requests == []
    assert OTP_CODE not in await session.html()


async def test_a_platform_tenant_also_takes_the_code_from_the_employers_domain(
    harness: Harness,
) -> None:
    """Seen live (Oracle Recruiting Cloud): the code comes from the employer's own
    domain, not from the ``*.oraclecloud.com`` apply host."""
    tenant = await harness.open(
        "pages/otp.html", host="acme.fa.us2.oraclecloud.com", goto=False, company="Acme Global"
    )
    assert tenant._otp_sender_names() == ["acmeglobal"]  # pyright: ignore[reportPrivateUsage]
    own_site = await harness.open(
        "pages/otp.html", goto=False, company="Acme Global", opportunity_id="opp-2"
    )
    assert own_site._otp_sender_names() == []  # pyright: ignore[reportPrivateUsage]


async def test_no_code_is_fetched_for_a_page_that_asks_for_none(harness: Harness) -> None:
    session = await harness.open("pages/otp_no_prompt.html")
    out = await session.fill_otp(FillOtpInput(target="css=#extra"))
    assert out.status is FillOtpStatus.REFUSED, out
    assert "does not ask" in out.detail
    assert harness.mail.requests == []


@pytest.mark.parametrize(
    ("error", "parks"),
    [
        ("net::ERR_HTTP2_PROTOCOL_ERROR", True),  # the site drops headless browsers
        ("net::ERR_CONNECTION_RESET", False),  # a passing network error: retried later
    ],
)
async def test_a_site_that_drops_the_headless_browser_parks_as_a_bot_wall(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, error: str, parks: bool
) -> None:
    """BF5: seen live on a careers site. Never disguised to get past; the job parks."""
    session = await harness.open("pages/form.html", goto=False)
    url = harness.site.url("pages/form.html")

    async def refuse(target: str, **kwargs: object) -> None:
        raise PlaywrightError(f"Page.goto: {error} at {target}")

    monkeypatch.setattr(session.page, "goto", refuse)
    if parks:
        with pytest.raises(Blocked) as blocked:
            await session.goto(url)
        assert blocked.value.reason is ParkReason.BOT_WALL
        assert "headless" in blocked.value.detail
    else:
        with pytest.raises(AdapterError):
            await session.goto(url)


async def test_a_step_that_does_not_move_on_says_what_blocks_it(harness: Harness) -> None:
    """Seen live on a Phenom portal: Next stayed on step 1 and the run could not tell
    why. The act output now lists the fields the page marks missing and its messages;
    once they are filled, Next moves on and nothing is listed."""
    session = await harness.open("pages/phenom_step.html")
    stuck = await session.act(_click("css=#next"))
    assert stuck.ok
    assert not stuck.navigated
    joined = " | ".join(stuck.blockers)
    assert "How did you hear about us?" in joined
    assert "Given Name(s)" in joined
    assert "Device Type" in joined  # required and empty, even without a page message
    assert "Please select the how did you hear about us?" in joined

    await session.act(
        ActInput(target="css=#applicantSource", action=ActAction.SELECT, value="LinkedIn")
    )
    await session.act(ActInput(target="css=#firstName", action=ActAction.TYPE, value="Asha"))
    await session.act(ActInput(target="css=#deviceType", action=ActAction.SELECT, value="Mobile"))
    moved = await session.act(_click("css=#next"))
    assert moved.ok
    assert moved.blockers == []  # the next step's empty fields are not blockers
    assert "My experience" in await session.html()


async def test_only_step_buttons_report_blockers(harness: Harness) -> None:
    session = await harness.open("pages/phenom_step.html")
    typed = await session.act(ActInput(target="css=#firstName", action=ActAction.TYPE, value="A"))
    assert typed.blockers == []


def _select(target: str, value: str) -> ActInput:
    return ActInput(target=target, action=ActAction.SELECT, value=value)


async def test_select_drives_custom_dropdowns_in_one_step(harness: Harness) -> None:
    """A button that opens a listbox and a type-to-filter combobox are set with one
    ``select`` each: open, filter, click the one matching option, check it shows."""
    session = await harness.open("pages/custom_dropdown.html")
    code = await session.act(_select("css=#code", "India (+91)"))
    assert code.ok, code.detail
    assert (await session.page.inner_text("#code")).strip() == "India (+91)"
    # A unique partial name is enough ("India" is only in "India (+91)").
    source = await session.act(_select("css=#source", "LinkedIn"))
    assert source.ok, source.detail  # the exact name wins over "LinkedIn Learning"
    assert await session.page.input_value("#source") == "LinkedIn"


async def test_select_never_picks_among_several_matches(harness: Harness) -> None:
    session = await harness.open("pages/custom_dropdown.html")
    twin = await session.act(_select("css=#twin", "Pune"))
    assert not twin.ok
    assert "2 options match" in twin.detail
    assert (await session.page.inner_text("#twin")).strip() == "Please Select"
    # Seen live: the one option starting with the answer wins over one containing it.
    qual = await session.act(_select("css=#qual", "Graduate"))
    assert qual.ok, qual.detail
    assert (await session.page.inner_text("#qual")).strip() == "Graduate/University"
    missing = await session.act(_select("css=#code", "Atlantis (+00)"))
    assert not missing.ok
    assert "no option" in missing.detail


async def test_select_never_presses_a_step_button(harness: Harness) -> None:
    """``select`` drives only an element marked as a dropdown: on Next it is refused, so a
    dry run (or a run held for approval) can never send a step through it (H4, H6)."""
    session = await harness.open("pages/phenom_step.html", dry_run=True)
    out = await session.act(_select("css=#next", "LinkedIn"))
    assert not out.ok
    assert out.refused is GateRefusalCode.UNKNOWN_TARGET
    # Still on step 1: Next was never pressed.
    assert await session.page.locator("#step1").count() == 1
    assert await session.page.locator("#step2").count() == 0


async def test_a_refused_link_to_a_hiring_platform_is_offered_for_allowing(
    harness: Harness,
) -> None:
    """Seen live: the Apply link of an employer's job page pointed to its tenant on a
    hiring platform (``acme.taleo.net``); the browser refused the click before any
    navigation, so the job parked as "low confidence" with nothing to allow. The host is
    kept now, so the park can name it (and approve-once may allow it on its own). A
    refused link to anywhere else (a policy page) is not a reason the job stopped."""
    session = await harness.open("pages/offsite_links.html")
    privacy = await session.act(_click("css=#privacy"))
    assert privacy.refused is GateRefusalCode.OFF_DOMAIN_NAVIGATION, privacy
    assert session.refused_hosts == []
    apply = await session.act(_click("css=#apply"))
    assert apply.refused is GateRefusalCode.OFF_DOMAIN_NAVIGATION, apply
    assert session.refused_hosts == ["acme.taleo.net"]


async def test_a_refused_link_under_the_employers_brand_tld_is_offered_for_allowing(
    harness: Harness,
) -> None:
    """Seen live (BNP Paribas): Apply on group.bnpparibas links to bwelcome.hr.bnpparibas;
    the refused click was not kept (the names differ), so the job parked low_confidence
    and was retried. Under the employer's own brand TLD the host is kept."""
    session = await harness.open(
        "pages/form.html", host="group.bnpparibas", goto=False, company="BNP Paribas"
    )
    note = session._note_refused_link  # pyright: ignore[reportPrivateUsage]
    note("https://www.other-careers.example/x")
    assert session.refused_hosts == []
    note("https://bwelcome.hr.bnpparibas/en/apply?job=1")
    assert session.refused_hosts == ["bwelcome.hr.bnpparibas"]


class _Frame:
    """A stand-in child frame: its URL and its parent's."""

    def __init__(self, url: str, parent: _Frame | None) -> None:
        self.url = url
        self.parent_frame = parent


async def test_a_hiring_platform_frame_embedded_by_the_job_page_is_offered_for_allowing(
    harness: Harness,
) -> None:
    """Seen live: the employer's careers page embedded its iCIMS application in an iframe
    on its tenant host, which was not pinned, so the run saw an empty page and parked as
    "low confidence". The tenant host is kept now, so the park names it and approve-once
    can allow that exact host. Analytics frames and frames an unpinned page embeds are
    not reasons the job stopped."""
    session = await harness.open("pages/form.html")
    note = session._note_platform_frame  # pyright: ignore[reportPrivateUsage]
    page = _Frame(session.page.url, None)
    note(cast("Frame", _Frame("https://www.googletagmanager.com/ns.html?id=GTM-1", page)))
    assert session.refused_hosts == []
    stranger = _Frame("https://elsewhere.example/", None)
    note(cast("Frame", _Frame("https://acme-careers.icims.com/jobs/1/login", stranger)))
    assert session.refused_hosts == []
    embedded = cast(
        "Frame", _Frame("https://acme-careers.icims.com/jobs/1/login?in_iframe=1", page)
    )
    note(embedded)
    note(embedded)  # read again on the next state: kept once
    assert session.refused_hosts == ["acme-careers.icims.com"]


async def test_a_selector_matching_several_elements_acts_on_the_visible_one(
    harness: Harness,
) -> None:
    """Seen live (LinkedIn): two "Easy Apply to this job" buttons, a collapsed (invisible)
    copy first; the click went to the copy and failed, and the job parked as broken."""
    session = await harness.open("pages/duplicate_buttons.html")
    out = await session.act(
        ActInput(target='role=button[name="Easy Apply to this job"]', action=ActAction.CLICK)
    )
    assert out.ok, out
    assert await session.page.locator("#opened").is_visible()
    assert await session.page.title() != "sticky"


async def test_select_matches_options_by_whole_words(harness: Harness) -> None:
    """Seen live (Angular Material): "0 days" matched "15 - 30 Days", "30 - 60 Days" and
    two more by their characters, and the select failed as ambiguous. Options match by
    whole words: "0 days" names none of them, and "1" is "1 year", not "10 years"."""
    session = await harness.open("pages/custom_dropdown.html")
    exact = await session.act(_select("css=#notice", "15 - 30 Days"))
    assert exact.ok, exact.detail
    assert (await session.page.inner_text("#notice")).strip() == "15 - 30 Days"
    years = await session.act(_select("css=#years", "1"))
    assert years.ok, years.detail
    assert (await session.page.inner_text("#years")).strip() == "1 year"
    none = await session.act(_select("css=#notice", "0 days"))
    assert not none.ok
    assert "no option" in none.detail
    assert (await session.page.inner_text("#notice")).strip() == "15 - 30 Days"


async def test_an_unlabelled_checkbox_is_named_by_the_text_beside_it(harness: Harness) -> None:
    """Seen live (Avature): the required "I accept the Candidate Privacy Policy" box has
    no label, only a bare id ("172") for a name, so in a model run the gate refused to
    tick it as untraced. Named by the text beside it, a plain consent box is ticked; a
    box beside a question the member has not answered is still refused (QA1)."""
    session = await harness.open("pages/unlabelled_consent.html")
    session.require_traced_answers(KnownValues())
    consent = await session.act(ActInput(target="css=#cb172", action=ActAction.CHECK))
    assert consent.ok, consent
    assert await session.page.is_checked("#cb172")
    licence = await session.act(ActInput(target="css=#cb181", action=ActAction.CHECK))
    assert licence.refused is GateRefusalCode.UNTRACED_ANSWER, licence
    assert session.untraced_fields == ["I hold a valid driving licence for this country"]


async def test_custom_styled_checkboxes_are_in_the_snapshot_and_ticked(harness: Harness) -> None:
    """Seen live: TurboHire's required privacy box (a transparent MUI input with only a
    field name, "termsCondition1", and its text in a sibling div) was missing from the
    snapshot and refused as untraced when clicked at its place. HuntingCube's terms box
    (an input with no pointer events inside its label) was ticked by a click on the
    label's centre, which opened the "Terms & Conditions" link and lost the form. Both
    are checkbox nodes named by their text and are ticked through the box drawn for them;
    the opt-in beside them stays refused (QA1)."""
    session = await harness.open("pages/custom_checkboxes.html")
    session.require_traced_answers(KnownValues())
    nodes = {n.name: n for n in (await session.observe(ObserveInput())).nodes}
    terms = nodes["I accept the Terms & Conditions and Privacy Policy"]
    privacy = nodes["I have read and understood the Testbed Privacy Policy*"]
    assert (terms.role, privacy.role) == ("checkbox", "checkbox")
    for node in (terms, privacy):
        out = await session.act(ActInput(target=node.ref, action=ActAction.CHECK))
        assert out.ok, out
    assert await session.page.is_checked("#accept")
    assert await session.page.is_checked("input[name=termsCondition1]")
    assert await session.page.evaluate("window.linkOpened") == []
    assert session.page.url.endswith("/pages/custom_checkboxes.html")
    save = nodes["Save this response & Unlock 1-Click Apply"]
    refused = await session.act(ActInput(target=save.ref, action=ActAction.CHECK))
    assert refused.refused is GateRefusalCode.UNTRACED_ANSWER, refused
    assert not await session.page.is_checked("#save")
    unticked = await session.act(ActInput(target=terms.ref, action=ActAction.UNCHECK))
    assert unticked.ok, unticked
    assert not await session.page.is_checked("#accept")
