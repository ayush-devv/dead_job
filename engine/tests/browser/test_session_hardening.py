"""Gate hardening (review round 1): change-based BF2 backstop, iframes, anchor and
container submits, the dry-run write guard, secret scrubbing and tenant pinning
(ADR-0005, R1, BF2, H4, SEC1, B4, S3)."""

from __future__ import annotations

import pytest

from snoozehire.browser.session import GatedSession
from snoozehire.contracts.adapters import ApplyStatus
from snoozehire.contracts.connectors import PortalAccount, SecretRef
from snoozehire.contracts.errors import GateRefusalCode
from snoozehire.contracts.policy import IdempotencyKey, SideEffectOutcome
from snoozehire.contracts.tools import (
    ActAction,
    ActInput,
    CredentialField,
    ExtractInput,
    FillCredentialInput,
    FillOtpInput,
    FillOtpStatus,
    ObserveInput,
    OtpKind,
    SubmitApplicationInput,
    SubmitStatus,
)
from tests.browser.conftest import Harness, browser_settings
from tests.browser.helpers import MEMBER, OTP_CODE, PASSWORD, FakeMail, StaticAccounts

pytestmark = pytest.mark.slow

KEY = IdempotencyKey.for_submit(MEMBER, "opp-1").value


async def _ref(session: GatedSession, name: str, *, nth: int = 0) -> str:
    snapshot = await session.observe(ObserveInput())
    matches = [n.ref for n in snapshot.nodes if n.name == name]
    if len(matches) <= nth:
        msg = f"no node named {name!r}: {[n.name for n in snapshot.nodes]}"
        raise AssertionError(msg)
    return matches[nth]


def _click(target: str) -> ActInput:
    return ActInput(target=target, action=ActAction.CLICK)


# --------------------------------------------------------------------------- BF2 baseline


@pytest.mark.parametrize("query", ["", "?applied=1"])
async def test_confirmation_text_on_the_apply_page_does_not_disable_the_backstop(
    harness: Harness, query: str
) -> None:
    """A "Thanks for applying!" footer (or ``?applied=1`` in a post-supplied link) on the
    landing page is only a baseline: the hidden-submit Next is still caught (R1)."""
    harness.site.state.post_routes["/footer-submit"] = "/pages/thanks.html"
    session = await harness.open(f"pages/footer_apply.html{query}")
    out = await session.act(_click("css=#sneaky-next"))
    assert out.submitted_unplanned, out
    assert session.submit_status is ApplyStatus.SUBMITTED_UNPLANNED
    assert harness.policy.keys[KEY] is SideEffectOutcome.DONE
    assert any(c == "submitted_unplanned" for c, _ in harness.events.calls)
    assert len(harness.site.state.posts("/footer-submit")) == 1
    # No second press is possible: the key is used.
    again = await session.submit_application(SubmitApplicationInput(target="css=#final"))
    assert again.refusal == GateRefusalCode.ALREADY_SUBMITTED.value


async def test_the_same_footer_on_the_next_step_is_not_a_confirmation(harness: Harness) -> None:
    harness.site.state.post_routes["/footer-submit"] = "/pages/footer_step3.html"
    session = await harness.open("pages/footer_apply.html")
    out = await session.act(_click("css=#sneaky-next"))
    assert out.ok, out
    assert out.navigated
    assert not out.submitted_unplanned
    assert session.submit_status is None
    assert KEY not in harness.policy.keys


async def test_submit_on_a_footer_page_that_does_not_change_is_unknown(harness: Harness) -> None:
    """``submit_application`` never reports SUBMITTED from text that was already there."""
    harness.site.state.post_routes["/footer-submit"] = "/pages/footer_apply.html"
    session = await harness.open("pages/footer_apply.html")
    out = await session.submit_application(SubmitApplicationInput(target="css=#final"))
    assert out.status is SubmitStatus.UNKNOWN, out
    assert harness.policy.keys[KEY] is SideEffectOutcome.UNCERTAIN
    assert session.submit_status is ApplyStatus.UNKNOWN


# --------------------------------------------------------------------------- iframes


async def test_hidden_submit_inside_a_pinned_iframe_is_caught(harness: Harness) -> None:
    harness.site.state.post_routes["/frame-submit"] = "/pages/thanks.html"
    session = await harness.open("pages/frame_host.html")
    ref = await _ref(session, "Next")
    out = await session.act(_click(ref))
    assert out.submitted_unplanned, out
    assert session.submit_status is ApplyStatus.SUBMITTED_UNPLANNED
    assert harness.policy.keys[KEY] is SideEffectOutcome.DONE
    assert len(harness.site.state.posts("/frame-submit")) == 1


async def test_review_heading_inside_an_iframe_gates_its_buttons(harness: Harness) -> None:
    session = await harness.open("pages/frame_review_host.html")
    snapshot = await session.observe(ObserveInput())
    by_name = {n.name: n for n in snapshot.nodes}
    assert by_name["Looks good"].submit_like
    assert not by_name["Edit"].submit_like
    out = await session.act(_click(by_name["Looks good"].ref))
    assert out.refused is GateRefusalCode.SUBMIT_LIKE_CONTROL
    assert harness.site.state.posts("/frame-submit") == []


# --------------------------------------------------------------------------- anchors, containers


@pytest.mark.parametrize("dry_run", [False, True])
async def test_anchor_styled_submit_controls_are_gated(harness: Harness, dry_run: bool) -> None:
    session = await harness.open("pages/anchor_submit.html", dry_run=dry_run)
    snapshot = await session.observe(ObserveInput())
    links = {n.name: n for n in snapshot.nodes if n.role in {"link", "button"}}
    assert links["Submit application"].submit_like
    assert links["Send"].submit_like
    assert links["Finish"].submit_like
    assert not links["Apply now"].submit_like
    for target in (
        links["Submit application"].ref,
        "css=#link-submit",
        "css=#js-submit",
        "css=#role-submit",
        "css=#div-submit",
    ):
        out = await session.act(_click(target))
        assert out.refused is GateRefusalCode.SUBMIT_LIKE_CONTROL, (target, out)
    assert harness.site.state.posts("/anchor-submit") == []
    assert session.submit_status is None
    # An ordinary link to another page still works.
    out = await session.act(_click(links["Apply now"].ref))
    assert out.ok, out
    assert "form.html" in out.url


async def test_containers_and_wrappers_never_press_a_submit(harness: Harness) -> None:
    from snoozehire.browser.learning import TracedSession

    session = await harness.open("pages/container.html")
    assert isinstance(session, TracedSession)  # the X6 learning loop can read its trace
    snapshot = await session.observe(ObserveInput())
    form_ref = next(n.ref for n in snapshot.nodes if n.role == "form")
    heading_ref = next(n.ref for n in snapshot.nodes if n.role == "heading")
    for action in (ActAction.CLICK, ActAction.CHECK, ActAction.UNCHECK):
        for target in (form_ref, heading_ref, "css=#tiny"):
            out = await session.act(ActInput(target=target, action=action))
            assert out.refused is GateRefusalCode.UNKNOWN_TARGET, (target, action, out)
    # A wrapper whose centre is a Submit button, and a panel holding one in a corner.
    for target in ("css=#wrap", "css=#panel"):
        out = await session.act(_click(target))
        assert out.refused is GateRefusalCode.SUBMIT_LIKE_CONTROL, (target, out)
    assert harness.site.state.posts("/container-submit") == []
    out = await session.act(ActInput(target="css=#city", action=ActAction.TYPE, value="Pune"))
    assert out.ok


# --------------------------------------------------------------------------- dry run


async def test_dry_run_never_sends_a_step(harness: Harness) -> None:
    """H4/H6: in a dry run (and a run held for approval) no step of the form is ever
    sent: not by a field's script, not by "Go", and not by a "Next" that would finish the
    application. Only a field's own XHR (autosave) goes out. The run stops ready there."""
    harness.site.state.post_routes["/dry-submit"] = "/pages/thanks.html"
    session = await harness.open("pages/dry_run.html", dry_run=True)
    assert harness.site.state.posts("/dry-background") == []  # no write outside an act
    # Typing may autosave (XHR from the field itself).
    typed = await session.act(ActInput(target="css=#notes", action=ActAction.TYPE, value="Hi"))
    assert typed.ok, typed
    assert len(harness.site.state.posts("/dry-autosave")) >= 1
    assert session.dry_run_stop is None
    steps = [
        ActInput(target="css=#country", action=ActAction.SELECT, value="India"),
        ActInput(target="css=#agree", action=ActAction.CHECK),
        _click("css=#go"),
        _click("css=#save"),
        _click("css=#next"),
    ]
    for step in steps:
        out = await session.act(step)
        assert out.refused is GateRefusalCode.GATE_CLOSED, (step, out)
        assert "dry run" in out.detail
        assert not out.submitted_unplanned
    assert harness.site.state.posts("/dry-submit") == []
    assert harness.site.state.posts("/dry-save") == []
    assert session.submit_status is None
    assert KEY not in harness.policy.keys  # nothing was submitted, so no key is spent
    stop = session.dry_run_stop
    assert stop is not None
    assert stop.endswith("/pages/dry_run.html")
    # The beacon the page sent while loading (outside any act) never went out.
    assert harness.site.state.posts("/dry-background") == []


async def test_the_dry_run_guard_only_applies_to_dry_runs(harness: Harness) -> None:
    harness.site.state.post_routes["/dry-submit"] = "/pages/dry_run.html"
    session = await harness.open("pages/dry_run.html")
    out = await session.act(ActInput(target="css=#country", action=ActAction.SELECT, value="India"))
    assert out.refused is None, out
    assert len(harness.site.state.posts("/dry-submit")) == 1
    # The load-time beacon goes out in a real run, so its absence above is the guard.
    assert len(harness.site.state.posts("/dry-background")) >= 1


# --------------------------------------------------------------------------- secrets


async def test_otp_never_comes_back_in_observe(harness: Harness) -> None:
    session = await harness.open("pages/otp.html")
    before = await session.observe(ObserveInput())
    assert next(n for n in before.nodes if n.name == "Verification code").value == ""
    out = await session.fill_otp(FillOtpInput(target="css=#code"))
    assert out.status is FillOtpStatus.FILLED
    snapshot = await session.observe(ObserveInput())
    assert OTP_CODE not in snapshot.model_dump_json()
    assert next(n for n in snapshot.nodes if n.name == "Verification code").value == "[secret]"
    act = await session.act(ActInput(target="css=#username", action=ActAction.TYPE, value="x"))
    assert OTP_CODE not in act.model_dump_json()


async def test_password_never_comes_back_even_when_the_page_shows_it(harness: Harness) -> None:
    ref = SecretRef(member_id=MEMBER, name="portal/127.0.0.1/password")
    await harness.secrets.put(ref, __import__("pydantic").SecretStr(PASSWORD))
    account = PortalAccount(
        member_id=MEMBER, host="127.0.0.1", email="asha.test@example.com", password_ref=ref
    )
    harness.policy.autonomy = harness.policy.autonomy.model_copy(update={"portal_sign_in": True})
    session = await harness.open(
        "pages/secrets.html", deps=harness.deps(accounts=StaticAccounts([account]))
    )
    filled = await session.fill_credential(
        FillCredentialInput(target="css=#password", field=CredentialField.PASSWORD)
    )
    assert filled.ok
    # Page text steers a click on "Show password" (type=text), then copies the value
    # into the title, the body text and a meta tag.
    for target in ("css=#show", "css=#leak"):
        out = await session.act(_click(target))
        assert out.ok, out
        assert PASSWORD not in out.model_dump_json()
    snapshot = await session.observe(ObserveInput())
    dumped = snapshot.model_dump_json()
    assert PASSWORD not in dumped
    assert "[secret]" in snapshot.title
    assert next(n for n in snapshot.nodes if n.name == "Password").value == "[secret]"
    extracted = await session.extract(
        ExtractInput(json_schema={"type": "object", "properties": {"title": {"type": "string"}}})
    )
    assert PASSWORD not in extracted.model_dump_json()
    assert all(PASSWORD not in repr(e) for e in session.trace)


async def test_verification_link_token_is_masked_in_urls(harness: Harness) -> None:
    token = "tok3n-9f8e7d6c5b4a39281706"
    link = harness.site.url(f"pages/form.html?token={token}&u=1")
    deps = harness.deps(mail=FakeMail(code=None, link=link))
    session = await harness.open("pages/otp.html", deps=deps)
    out = await session.fill_otp(FillOtpInput(kind=OtpKind.LINK))
    assert out.status is FillOtpStatus.LINK_OPENED
    snapshot = await session.observe(ObserveInput())
    assert token not in snapshot.model_dump_json()
    assert "form.html" in snapshot.url  # a masked URL: the page is still recognisable
    assert "token=[secret]" in snapshot.url
    act = await session.act(ActInput(target="css=#first_name", action=ActAction.TYPE, value="A"))
    assert token not in act.model_dump_json()


# --------------------------------------------------------------------------- tenants


async def test_another_tenant_on_the_same_ats_host_is_refused(harness: Harness) -> None:
    """With 127.0.0.1 declared a path-tenant ATS host, ``/pages/...`` is the job's
    tenant and ``/portals/...`` is another company's: typing and Submit are refused there,
    as a link in untrusted JD text to an attacker's tenant would be (S3)."""
    harness.site.state.post_routes["/pages/tenant-submit"] = "/pages/thanks.html"
    settings = browser_settings(tenant_path_hosts={"127.0.0.1": "acme-ats"})
    session = await harness.open("pages/tenant_form.html", settings=settings)
    own = await session.act(ActInput(target="css=#first_name", action=ActAction.TYPE, value="A"))
    assert own.ok, own
    await session.goto(harness.site.url("portals/testbed/review.html"))
    other = await session.submit_application(SubmitApplicationInput(target="css=#submit"))
    assert other.status is SubmitStatus.REFUSED
    assert other.refusal == GateRefusalCode.OFF_DOMAIN_NAVIGATION.value
    await session.goto(harness.site.url("portals/testbed/step1.html"))
    typed = await session.act(
        ActInput(target="css=#first_name", action=ActAction.TYPE, value="Asha")
    )
    assert typed.refused is GateRefusalCode.OFF_DOMAIN_TYPING, typed
    assert await session.page.input_value("#first_name") == ""
    assert harness.site.state.posts("/tb/submit") == []
    assert KEY not in harness.policy.keys
    # Back on the job's own tenant, Submit works.
    await session.goto(harness.site.url("pages/tenant_form.html"))
    await session.act(ActInput(target="css=#first_name", action=ActAction.TYPE, value="Asha"))
    done = await session.submit_application(SubmitApplicationInput(target="css=#final"))
    assert done.status is SubmitStatus.SUBMITTED, done
    assert len(harness.site.state.posts("/pages/tenant-submit")) == 1


async def test_submit_whose_form_posts_off_the_pin_is_refused(harness: Harness) -> None:
    session = await harness.open("pages/offsite_action.html")
    out = await session.submit_application(SubmitApplicationInput(target="css=#submit"))
    assert out.status is SubmitStatus.REFUSED, out
    assert out.refusal == GateRefusalCode.OFF_DOMAIN_NAVIGATION.value
    assert harness.site.state.posts("/steal") == []
    assert KEY not in harness.policy.keys
