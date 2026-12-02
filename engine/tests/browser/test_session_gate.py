"""The submit gate inside ``act`` and ``observe`` (ADR-0005 decision 4, R1, S3)."""

from __future__ import annotations

from pathlib import Path

import pytest

from snoozehire.contracts.errors import GateRefusalCode
from snoozehire.contracts.tools import ActAction, ActInput, ObserveInput, UploadArtifact
from tests.browser.conftest import Harness, browser_settings

pytestmark = pytest.mark.slow


async def _ref(harness_session: object, name: str) -> str:
    from snoozehire.browser.session import GatedSession

    assert isinstance(harness_session, GatedSession)
    snapshot = await harness_session.observe(ObserveInput())
    for node in snapshot.nodes:
        if node.name == name:
            return node.ref
    msg = f"no node named {name!r}: {[n.name for n in snapshot.nodes]}"
    raise AssertionError(msg)


async def test_observe_marks_submit_controls(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    snapshot = await session.observe(ObserveInput())
    by_name = {n.name: n for n in snapshot.nodes}
    assert by_name["Submit application"].submit_like
    assert not by_name["Next"].submit_like
    assert not by_name["Send verification code"].submit_like
    assert by_name["First name *"].role == "textbox"
    assert by_name["First name *"].required
    assert by_name["Notice period"].options == ["Select", "15 days", "30 days"]
    assert all(n.ref.startswith("e") for n in snapshot.nodes)
    assert snapshot.url.startswith("http://127.0.0.1")


async def test_observe_keeps_each_dropdowns_options_by_ref(harness: Harness) -> None:
    """``lookup_answer`` reads a dropdown's options by ref when the model leaves them
    out; they are what this observe showed, and a new observe replaces them."""
    from snoozehire.browser.session import GatedSession

    session = await harness.open("pages/form.html")
    assert isinstance(session, GatedSession)
    snapshot = await session.observe(ObserveInput())
    notice = next(n for n in snapshot.nodes if n.name == "Notice period")
    first = next(n for n in snapshot.nodes if n.name == "First name *")
    assert session.field_choices(notice.ref) == ("Notice period", notice.options)
    assert session.field_choices(first.ref) is None  # a text box has no options
    assert session.field_choices("e999") is None
    again = await session.observe(ObserveInput(max_nodes=1))
    assert all(session.field_choices(n.ref) is None for n in again.nodes if not n.options)
    if notice.ref not in {n.ref for n in again.nodes}:
        assert session.field_choices(notice.ref) is None


async def test_an_account_forms_create_button_is_a_step_not_the_submit(harness: Harness) -> None:
    """Seen live on SuccessFactors: "Create Account" in a form with two password fields
    is a step of the application; the same name in a form without one stays gated."""
    session = await harness.open("pages/create_account.html")
    snapshot = await session.observe(ObserveInput())
    by_name = {n.name: n for n in snapshot.nodes}
    assert not by_name["Create Account"].submit_like
    assert by_name["Register"].submit_like


async def test_fields_in_open_shadow_roots_are_seen_and_stay_gated(harness: Harness) -> None:
    """Seen live on SuccessFactors: a UI5 date picker keeps its input in a shadow root,
    so the run never saw "Date Of Birth" and the form was refused. The snapshot walks
    open shadow roots; a Submit inside one is still a Submit."""
    session = await harness.open("pages/shadow_fields.html")
    snapshot = await session.observe(ObserveInput())
    by_name = {n.name: n for n in snapshot.nodes}
    assert by_name["Date Of Birth"].role == "textbox"
    assert by_name["Submit application"].submit_like
    out = await session.act(
        ActInput(target=by_name["Date Of Birth"].ref, action=ActAction.TYPE, value="01/02/1990")
    )
    assert out.ok, out
    inner = "document.querySelector('#dob').shadowRoot.querySelector('input').value"
    assert await session.page.evaluate(inner) == "01/02/1990"
    out = await session.act(
        ActInput(target=by_name["Submit application"].ref, action=ActAction.CLICK)
    )
    assert out.refused is GateRefusalCode.SUBMIT_LIKE_CONTROL
    assert harness.site.state.posts("/profile/saved") == []


async def test_act_refuses_submit_and_never_posts(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    ref = await _ref(session, "Submit application")
    out = await session.act(ActInput(target=ref, action=ActAction.CLICK))
    assert not out.ok
    assert out.refused is GateRefusalCode.SUBMIT_LIKE_CONTROL
    assert harness.site.state.posts("/submit") == []
    # Selectors used by tier-1 adapters go through the same gate.
    out = await session.act(ActInput(target="css=#submit", action=ActAction.CLICK))
    assert out.refused is GateRefusalCode.SUBMIT_LIKE_CONTROL
    assert harness.site.state.posts("/submit") == []


async def test_act_types_selects_checks_and_uploads(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    steps = [
        ActInput(target="css=#first_name", action=ActAction.TYPE, value="Asha"),
        ActInput(target="css=#email", action=ActAction.TYPE, value="asha.test@example.com"),
        ActInput(target="css=#notice", action=ActAction.SELECT, value="30 days"),
        ActInput(target="css=input[value=no]", action=ActAction.CHECK),
        ActInput(target="css=#terms", action=ActAction.CHECK),
        ActInput(target="css=#resume", action=ActAction.UPLOAD, artifact=UploadArtifact.RESUME),
        ActInput(target="css=#next", action=ActAction.CLICK),
    ]
    for step in steps:
        out = await session.act(step)
        assert out.ok, (step, out)
    page = session.page
    assert await page.input_value("#first_name") == "Asha"
    assert await page.input_value("#notice") == "30"
    assert await page.is_checked("input[value=no]")
    assert await page.is_checked("#terms")
    assert await page.is_visible("#more")
    files = await page.eval_on_selector("#resume", "e => e.files.length")
    assert files == 1
    assert harness.site.state.posts("/submit") == []
    # The trace never stores typed values (BF3).
    assert all("Asha" not in e.value_hint for e in session.trace)


async def test_enter_is_never_sent_in_a_field(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    out = await session.act(
        ActInput(target="css=#first_name", action=ActAction.TYPE, value="Asha\n")
    )
    assert out.refused is GateRefusalCode.ENTER_IN_FIELD
    assert harness.site.state.posts("/submit") == []
    out = await session.act(ActInput(target="css=#summary", action=ActAction.TYPE, value="a\nb"))
    assert out.ok


async def test_unknown_target_and_non_select(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    out = await session.act(ActInput(target="e999", action=ActAction.CLICK))
    assert out.refused is GateRefusalCode.UNKNOWN_TARGET
    out = await session.act(ActInput(target="#first_name", action=ActAction.CLICK))
    assert out.refused is GateRefusalCode.UNKNOWN_TARGET
    out = await session.act(ActInput(target="css=#first_name", action=ActAction.SELECT, value="x"))
    assert out.refused is GateRefusalCode.UNKNOWN_TARGET


async def test_no_cover_letter_upload(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    out = await session.act(
        ActInput(
            target="css=#resume", action=ActAction.UPLOAD, artifact=UploadArtifact.COVER_LETTER
        )
    )
    assert out.refused is GateRefusalCode.UPLOAD_NOT_ALLOWED


def _tamper(path: str) -> None:
    Path(path).write_bytes(b"tampered")


async def test_changed_resume_file_is_refused(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    _tamper(session.job.resume.path)
    out = await session.act(
        ActInput(target="css=#resume", action=ActAction.UPLOAD, artifact=UploadArtifact.RESUME)
    )
    assert out.refused is GateRefusalCode.UPLOAD_NOT_ALLOWED


async def test_review_step_buttons_are_submit_like(harness: Harness) -> None:
    session = await harness.open("pages/review.html")
    snapshot = await session.observe(ObserveInput())
    by_name = {n.name: n for n in snapshot.nodes}
    assert by_name["Looks good"].submit_like
    assert by_name["Submit"].submit_like
    assert not by_name["Edit"].submit_like
    out = await session.act(ActInput(target="css=#confirm", action=ActAction.CLICK))
    assert out.refused is GateRefusalCode.SUBMIT_LIKE_CONTROL
    assert harness.site.state.posts("/submit") == []


async def test_step_submit_button_policy(harness: Harness) -> None:
    session = await harness.open("pages/multistep.html")
    out = await session.act(ActInput(target="css=#next", action=ActAction.CLICK))
    assert out.ok
    assert out.navigated
    assert "hidden_submit" in out.url

    strict = browser_settings(allow_step_advance_submit=False)
    strict_session = await harness.open(
        "pages/multistep.html", settings=strict, opportunity_id="opp-2"
    )
    out = await strict_session.act(ActInput(target="css=#next", action=ActAction.CLICK))
    assert out.refused is GateRefusalCode.SUBMIT_LIKE_CONTROL


async def test_stuck_repeats_are_parked(harness: Harness) -> None:
    from snoozehire.contracts.errors import Parked
    from snoozehire.contracts.jobs import ParkReason

    session = await harness.open("pages/form.html")
    step = ActInput(target="css=#internal", action=ActAction.SCROLL)
    await session.act(step)
    await session.act(step)
    with pytest.raises(Parked) as info:
        await session.act(step)
    assert info.value.reason is ParkReason.STUCK
