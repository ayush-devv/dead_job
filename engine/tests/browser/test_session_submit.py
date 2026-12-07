"""``submit_application`` and the BF2 backstop (R1, A6, A7, BF2, BF3, H4, H7, S1)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from playwright.async_api import Error as PlaywrightError

from snoozehire.browser.services import is_held
from snoozehire.browser.session import GatedSession
from snoozehire.contracts.adapters import ApplyStatus
from snoozehire.contracts.errors import GateRefusalCode
from snoozehire.contracts.policy import BudgetKind, IdempotencyKey, PolicyRefusal, SideEffectOutcome
from snoozehire.contracts.tools import (
    ActAction,
    ActInput,
    EvidenceKind,
    ObserveInput,
    SubmitApplicationInput,
    SubmitStatus,
)
from tests.browser.conftest import Harness
from tests.browser.helpers import MEMBER

pytestmark = pytest.mark.slow

SUBMIT = SubmitApplicationInput(target="css=#submit")


async def _open_filled(harness: Harness, **kw: Any) -> GatedSession:
    session = await harness.open("pages/form.html", **kw)
    for target, value in (("css=#first_name", "Asha"), ("css=#email", "asha.test@example.com")):
        out = await session.act(ActInput(target=target, action=ActAction.TYPE, value=value))
        assert out.ok
    return session


async def test_incomplete_form_is_refused_before_authorising(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    out = await session.submit_application(SUBMIT)
    assert out.status is SubmitStatus.REFUSED
    assert out.refusal == GateRefusalCode.FORM_INCOMPLETE.value
    assert "First name" in out.detail
    assert harness.policy.keys == {}
    assert harness.site.state.posts("/submit") == []


async def test_an_unnamed_required_stand_in_is_named_by_its_question(harness: Harness) -> None:
    """Seen live (Greenhouse): react-select type-aheads left unpicked kept their hidden,
    unnamed required stand-ins empty, and the job parked as "fill these fields first:
    text, text, text, text". The stand-in is named by its question's label."""
    session = await harness.open("pages/react_select_required.html")
    out = await session.submit_application(SUBMIT)
    assert out.refusal == GateRefusalCode.FORM_INCOMPLETE.value, out
    assert out.detail.endswith("fill these fields first: Location (City)*"), out.detail
    assert harness.site.state.posts("/submit") == []


async def test_gated_submit_exactly_once(harness: Harness) -> None:
    session = await _open_filled(harness)
    out = await session.submit_application(SUBMIT)
    assert out.status is SubmitStatus.SUBMITTED, out
    assert out.confirmation_url
    assert "thanks" in out.confirmation_url
    kinds = {e.kind for e in out.evidence}
    assert {EvidenceKind.SCREENSHOT, EvidenceKind.PAGE_HTML, EvidenceKind.CONFIRMATION} <= kinds
    assert len(harness.site.state.posts("/submit")) == 1
    key = IdempotencyKey.for_submit(MEMBER, "opp-1").value
    assert harness.policy.keys[key] is SideEffectOutcome.DONE
    assert ("submitted", out.detail) in [(c, d) for c, d in harness.events.calls] or any(
        c == "submitted" for c, _ in harness.events.calls
    )
    assert session.submit_status is ApplyStatus.SUBMITTED
    # A second press is refused by the session, and acts are refused too.
    again = await session.submit_application(SUBMIT)
    assert again.status is SubmitStatus.REFUSED
    assert again.refusal == GateRefusalCode.ALREADY_SUBMITTED.value
    act = await session.act(ActInput(target="css=h1", action=ActAction.CLICK))
    assert act.refused is GateRefusalCode.ALREADY_SUBMITTED
    assert len(harness.site.state.posts("/submit")) == 1


async def test_second_session_same_job_is_a_duplicate(harness: Harness) -> None:
    first = await _open_filled(harness)
    assert (await first.submit_application(SUBMIT)).status is SubmitStatus.SUBMITTED
    second = await _open_filled(harness)
    out = await second.submit_application(SUBMIT)
    assert out.status is SubmitStatus.REFUSED
    assert out.refusal == PolicyRefusal.DUPLICATE.value
    assert len(harness.site.state.posts("/submit")) == 1


async def test_engine_error_after_the_click_records_uncertain_not_reserved(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R1/BF2/H3: an error that is not a Playwright error (or a cancellation) between
    # authorize() and complete() must never leave the key "reserved" with nobody to
    # finish it: it becomes "uncertain" and the job "unknown", for a re-check.
    session = await _open_filled(harness)

    async def broken(detail: str, **_: Any) -> Any:
        raise RuntimeError("engine failed while waiting for the confirmation")

    monkeypatch.setattr(session, "_await_confirmation", broken)
    with pytest.raises(RuntimeError):
        await session.submit_application(SUBMIT)

    key = IdempotencyKey.for_submit(MEMBER, "opp-1").value
    assert harness.policy.keys[key] is SideEffectOutcome.UNCERTAIN
    assert await harness.policy.key_status(MEMBER, key) == "uncertain"
    assert session.submit_status is ApplyStatus.UNKNOWN
    assert [c for c, _ in harness.events.calls].count("unknown") == 1
    assert len(harness.site.state.posts("/submit")) == 1  # it was pressed: re-check, never retry
    again = await session.submit_application(SUBMIT)
    assert again.refusal == GateRefusalCode.ALREADY_SUBMITTED.value


async def test_cancellation_after_the_click_records_uncertain(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await _open_filled(harness)

    async def cancelled(detail: str, **_: Any) -> Any:
        raise asyncio.CancelledError

    monkeypatch.setattr(session, "_await_confirmation", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await session.submit_application(SUBMIT)
    key = IdempotencyKey.for_submit(MEMBER, "opp-1").value
    assert harness.policy.keys[key] is SideEffectOutcome.UNCERTAIN


async def test_engine_error_before_the_click_releases_the_key(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await _open_filled(harness)
    key = IdempotencyKey.for_submit(MEMBER, "opp-1").value
    original = session._facts  # pyright: ignore[reportPrivateUsage]

    async def facts_until_authorised(handle: Any) -> Any:
        if key in harness.policy.keys:
            raise RuntimeError("engine failed before pressing Submit")
        return await original(handle)

    monkeypatch.setattr(session, "_facts", facts_until_authorised)
    with pytest.raises(RuntimeError):
        await session.submit_application(SUBMIT)

    assert key not in harness.policy.keys  # released: nothing was pressed
    assert harness.policy.completed[-1][1] is SideEffectOutcome.NOT_PERFORMED
    assert harness.policy.used.get((MEMBER, BudgetKind.APPLICATIONS_PER_DAY, None), 0) == 0
    assert harness.site.state.posts("/submit") == []


async def test_kill_switch_stops_submit(harness: Harness) -> None:
    session = await _open_filled(harness)
    await harness.policy.kill_switch.engage(member_id=None, reason="test", actor="admin:test")
    out = await session.submit_application(SUBMIT)
    assert out.status is SubmitStatus.REFUSED
    assert out.refusal == PolicyRefusal.KILL_SWITCH.value
    assert harness.site.state.posts("/submit") == []


async def test_cap_refuses_submit(harness: Harness) -> None:
    harness.limit(BudgetKind.APPLICATIONS_PER_DAY, 0)
    session = await _open_filled(harness)
    out = await session.submit_application(SUBMIT)
    assert out.status is SubmitStatus.REFUSED
    assert out.refusal == PolicyRefusal.CAP_REACHED.value
    assert harness.site.state.posts("/submit") == []
    # Refused before pressing: the key was never reserved.
    assert IdempotencyKey.for_submit(MEMBER, "opp-1").value not in harness.policy.keys


async def test_autonomy_off_refuses_submit(harness: Harness) -> None:
    harness.policy.autonomy = harness.policy.autonomy.model_copy(update={"submit": False})
    session = await _open_filled(harness)
    out = await session.submit_application(SUBMIT)
    assert out.refusal == PolicyRefusal.AUTONOMY_OFF.value
    assert harness.site.state.posts("/submit") == []


async def test_ats_loop_must_be_done(harness: Harness) -> None:
    harness.gate.ready_value = False
    session = await _open_filled(harness)
    out = await session.submit_application(SUBMIT)
    assert out.refusal == GateRefusalCode.ATS_LOOP_INCOMPLETE.value
    assert harness.site.state.posts("/submit") == []


async def test_tracker_recheck_refuses(harness: Harness) -> None:
    harness.events.already = True
    session = await _open_filled(harness)
    out = await session.submit_application(SUBMIT)
    assert out.refusal == GateRefusalCode.ALREADY_SUBMITTED.value
    assert harness.site.state.posts("/submit") == []


async def test_evidence_is_required_when_auto_capture_is_off(harness: Harness) -> None:
    from tests.browser.conftest import browser_settings

    session = await _open_filled(
        harness, settings=browser_settings(auto_capture_pre_submit_evidence=False)
    )
    out = await session.submit_application(SUBMIT)
    assert out.refusal == GateRefusalCode.EVIDENCE_MISSING.value
    await session.save_evidence(EvidenceKind.SCREENSHOT, "pre-submit")
    await session.save_evidence(EvidenceKind.PAGE_HTML, "pre-submit")
    out = await session.submit_application(SUBMIT)
    assert out.status is SubmitStatus.SUBMITTED


async def test_dry_run_never_presses(harness: Harness) -> None:
    session = await _open_filled(harness, dry_run=True)
    out = await session.submit_application(SUBMIT)
    assert out.status is SubmitStatus.DRY_RUN
    assert out.evidence, "dry runs keep the same evidence (BF3)"
    assert harness.site.state.posts("/submit") == []
    assert harness.policy.keys == {}


async def test_no_confirmation_is_unknown_and_keeps_the_key(harness: Harness) -> None:
    harness.site.state.post_routes["/submit"] = "/pages/form.html"
    session = await _open_filled(harness)
    out = await session.submit_application(SUBMIT)
    assert out.status is SubmitStatus.UNKNOWN
    key = IdempotencyKey.for_submit(MEMBER, "opp-1").value
    assert harness.policy.keys[key] is SideEffectOutcome.UNCERTAIN
    assert any(c == "unknown" for c, _ in harness.events.calls)
    again = await session.submit_application(SUBMIT)
    assert again.status is SubmitStatus.REFUSED
    assert len(harness.site.state.posts("/submit")) == 1


async def test_begin_submit_with_a_confirmation_settles_at_once(harness: Harness) -> None:
    session = await _open_filled(harness)
    out = await session.begin_submit(SUBMIT)
    assert out.status is SubmitStatus.SUBMITTED, out
    assert not is_held(out)
    settle = await session.settle_submit()
    assert settle.status is SubmitStatus.REFUSED  # nothing is held
    assert len(harness.site.state.posts("/submit")) == 1


async def test_held_submit_is_recorded_once_by_settle(harness: Harness) -> None:
    """Naukri: Apply sends the application, then the site asks its questions. The
    press holds its outcome open; settling records it exactly once (R1, BF2)."""
    harness.site.state.post_routes["/submit"] = "/pages/form.html"
    session = await _open_filled(harness)
    out = await session.begin_submit(SUBMIT)
    assert is_held(out), out
    key = IdempotencyKey.for_submit(MEMBER, "opp-1").value
    assert await harness.policy.key_status(MEMBER, key) == "reserved"
    # It may have gone out: never "nothing pressed" while held (BF2).
    assert session.submit_status is ApplyStatus.UNKNOWN
    assert "unknown" not in [c for c, _ in harness.events.calls]
    again = await session.begin_submit(SUBMIT)
    assert again.refusal == GateRefusalCode.ALREADY_SUBMITTED.value  # one press only
    settled = await session.settle_submit()
    assert settled.status is SubmitStatus.UNKNOWN
    assert not is_held(settled)
    assert harness.policy.keys[key] is SideEffectOutcome.UNCERTAIN
    assert [c for c, _ in harness.events.calls].count("unknown") == 1
    assert (await session.settle_submit()).status is SubmitStatus.REFUSED
    assert (await session.submit_application(SUBMIT)).status is SubmitStatus.REFUSED
    assert len(harness.site.state.posts("/submit")) == 1


async def test_confirmation_after_the_questions_is_the_held_submit(harness: Harness) -> None:
    """The confirmation an answer's Save shows is the held press's outcome: never a
    second, unplanned submit."""
    harness.site.state.post_routes["/submit"] = "/pages/held_questions.html"
    session = await _open_filled(harness)
    assert is_held(await session.begin_submit(SUBMIT))
    typed = await session.act(ActInput(target="css=#notice", action=ActAction.TYPE, value="30"))
    assert typed.ok, typed
    saved = await session.act(ActInput(target="css=#save", action=ActAction.CLICK))
    assert saved.ok, saved
    assert not saved.submitted_unplanned
    settled = await session.settle_submit()
    assert settled.status is SubmitStatus.SUBMITTED, settled
    key = IdempotencyKey.for_submit(MEMBER, "opp-1").value
    assert harness.policy.keys[key] is SideEffectOutcome.DONE
    calls = [c for c, _ in harness.events.calls]
    assert calls.count("submitted") == 1
    assert "submitted_unplanned" not in calls
    assert session.submit_status is ApplyStatus.SUBMITTED


async def test_a_confirmation_an_observe_sees_while_held_is_the_held_submit(
    harness: Harness,
) -> None:
    """The site moves to its confirmation page on its own while the press is held; a
    snapshot (observe) sees it first. It is still the held press's outcome."""
    harness.site.state.post_routes["/submit"] = "/pages/held_questions.html"
    session = await _open_filled(harness)
    assert is_held(await session.begin_submit(SUBMIT))
    await session.page.evaluate("location.href = '/pages/thanks.html'")
    await session.page.wait_for_url("**/thanks.html")
    await session.observe(ObserveInput())
    settled = await session.settle_submit()
    assert settled.status is SubmitStatus.SUBMITTED, settled
    calls = [c for c, _ in harness.events.calls]
    assert calls.count("submitted") == 1
    assert "submitted_unplanned" not in calls


async def test_a_held_submit_left_open_is_unknown_on_close(harness: Harness) -> None:
    harness.site.state.post_routes["/submit"] = "/pages/form.html"
    session = await _open_filled(harness)
    assert is_held(await session.begin_submit(SUBMIT))
    await session.close()
    key = IdempotencyKey.for_submit(MEMBER, "opp-1").value
    assert harness.policy.keys[key] is SideEffectOutcome.UNCERTAIN
    assert [c for c, _ in harness.events.calls].count("unknown") == 1


async def test_hidden_submit_next_is_caught_by_the_backstop(harness: Harness) -> None:
    session = await harness.open("pages/hidden_submit.html")
    out = await session.act(ActInput(target="css=#sneaky-next", action=ActAction.CLICK))
    assert out.ok
    assert out.confirmation_detected
    assert out.submitted_unplanned
    assert session.submit_status is ApplyStatus.SUBMITTED_UNPLANNED
    key = IdempotencyKey.for_submit(MEMBER, "opp-1").value
    assert harness.policy.keys[key] is SideEffectOutcome.DONE
    assert any(c == "submitted_unplanned" for c, _ in harness.events.calls)
    # No duplicate is possible afterwards, in this session or another one.
    out = await session.submit_application(SUBMIT)
    assert out.refusal == GateRefusalCode.ALREADY_SUBMITTED.value
    other = await _open_filled(harness)
    out = await other.submit_application(SUBMIT)
    assert out.refusal == PolicyRefusal.DUPLICATE.value
    assert len(harness.site.state.posts("/submit")) == 1
    assert any(e.kind is EvidenceKind.CONFIRMATION for e in session.evidence)


async def test_backstop_consumes_key_even_at_cap(harness: Harness) -> None:
    harness.limit(BudgetKind.APPLICATIONS_PER_DAY, 0)
    session = await harness.open("pages/hidden_submit.html")
    out = await session.act(ActInput(target="css=#sneaky-next", action=ActAction.CLICK))
    assert out.submitted_unplanned
    key = IdempotencyKey.for_submit(MEMBER, "opp-1").value
    assert harness.policy.keys[key] is SideEffectOutcome.DONE


async def test_confirmation_already_on_page_is_not_unplanned(harness: Harness) -> None:
    session = await harness.open("pages/thanks.html")
    # A heading is a container, never a click target (a click lands on its centre).
    heading = await session.act(ActInput(target="css=h1", action=ActAction.CLICK))
    assert heading.refused is GateRefusalCode.UNKNOWN_TARGET
    out = await session.act(ActInput(target="css=p", action=ActAction.CLICK))
    assert out.ok
    assert out.confirmation_detected
    assert not out.submitted_unplanned
    assert session.submit_status is None


async def test_a_failing_full_page_screenshot_falls_back_to_the_visible_page(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen live: the full-page capture failed on a long form, the pre-submit evidence
    was missing and the submit was refused. The visible page (still masked) is used."""
    session = await _open_filled(harness)
    page = session._page  # pyright: ignore[reportPrivateUsage]
    real = page.screenshot
    calls: list[bool | None] = []

    async def screenshot(**kw: Any) -> bytes:
        calls.append(kw.get("full_page"))
        assert kw.get("mask") is not None  # never without the secret masks (BF3)
        if kw.get("full_page"):
            raise PlaywrightError("Unable to capture screenshot")
        return await real(**kw)

    monkeypatch.setattr(page, "screenshot", screenshot)
    out = await session.submit_application(SUBMIT)
    assert out.status is SubmitStatus.SUBMITTED
    assert calls[:2] == [True, False]


async def test_when_no_screenshot_works_nothing_is_submitted_and_it_says_why(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await _open_filled(harness)
    page = session._page  # pyright: ignore[reportPrivateUsage]

    async def screenshot(**kw: Any) -> bytes:
        raise PlaywrightError("Unable to capture screenshot")

    monkeypatch.setattr(page, "screenshot", screenshot)
    out = await session.submit_application(SUBMIT)
    assert out.refusal == GateRefusalCode.EVIDENCE_MISSING.value
    assert "could not capture" in out.detail  # not "save a screenshot": no such tool
    assert harness.site.state.posts("/submit") == []


async def test_a_form_the_site_kept_open_with_errors_was_not_sent(harness: Harness) -> None:
    """Seen live (a careers portal): Submit was pressed with a required custom field
    empty; the site showed "This field is required", sent nothing, and the job was
    recorded as maybe sent. Now: refused with the site's errors, key released, so the
    run fixes the field and submits again in the same session."""
    session = await harness.open("pages/custom_validation.html")
    out = await session.act(ActInput(target="css=#first_name", action=ActAction.TYPE, value="Asha"))
    assert out.ok
    first = await session.submit_application(SUBMIT)
    assert first.status is SubmitStatus.REFUSED, first
    assert first.refusal == GateRefusalCode.FORM_INCOMPLETE.value
    assert "This field is required" in first.detail
    assert harness.site.state.posts("/submit") == []
    key = IdempotencyKey.for_submit(MEMBER, "opp-1").value
    assert harness.policy.keys.get(key) is not SideEffectOutcome.UNCERTAIN  # released

    checked = await session.act(ActInput(target="css=#consent", action=ActAction.CHECK))
    assert checked.ok
    second = await session.submit_application(SUBMIT)
    assert second.status is SubmitStatus.SUBMITTED, second
    assert len(harness.site.state.posts("/submit")) == 1
