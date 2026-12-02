"""The Naukri adapter on a fictional Naukri-style page: the Apply click sends, the
recruiter's questions come after it in a drawer (synthetic data, never the real site)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from snoozehire.adapters import NaukriAdapter, run_apply
from snoozehire.adapters.base import AppliesOffsite
from snoozehire.adapters.fields import question_key
from snoozehire.browser.naukri import NaukriMeter
from snoozehire.contracts.adapters import ApplyContext, ApplyOutcome, ApplyStatus
from snoozehire.contracts.errors import GateRefusalCode
from snoozehire.contracts.jobs import ParkReason, PortalKind
from snoozehire.contracts.policy import BudgetKind, IdempotencyKey, SideEffectOutcome
from snoozehire.contracts.resume import ScreeningQuestion
from snoozehire.contracts.tools import ActAction, ActInput
from tests.browser.conftest import NAUKRI_APPLY_PATH, NAUKRI_HOST, Harness, browser_settings
from tests.browser.helpers import MEMBER
from tests.contracts.fakes import StaticAnswerProvider

pytestmark = pytest.mark.slow

JOB = "portals/naukri/job-listings-backend-engineer-globex-pune-1-to-3-years-123456789.html"
NOTICE = "What is your notice period?"
CTC = "What is your current CTC in lakhs per annum?"
RELOCATE = "Are you willing to relocate to Pune?"
STACK = "Which of these have you used at work?"
SIDE = "Describe your favourite side project in one line"
EXP = "Please enter your total experience in years"
SAVED = {
    question_key(NOTICE): "1 Month",
    question_key(CTC): "12",
    question_key(RELOCATE): "Yes",
    question_key(STACK): "Python, Go",
    question_key(EXP): "4",
}


class WaitingAnswers(StaticAnswerProvider):
    """Saved answers that also keep the questions a run skipped (ON8)."""

    def __init__(self, answers: dict[str, str]) -> None:
        super().__init__(answers)
        self.waiting: list[tuple[str, str]] = []

    async def note_waiting(self, question: ScreeningQuestion, where: str) -> None:
        self.waiting.append((question.text, where))


async def _run(
    harness: Harness,
    query: str = "",
    *,
    answers: StaticAnswerProvider | None = None,
    adapter: NaukriAdapter | None = None,
    **open_kw: Any,
) -> tuple[ApplyOutcome, Any]:
    settings = naukri_settings()
    session = await harness.open(
        f"{JOB}{query}", host=NAUKRI_HOST, portal=PortalKind.NAUKRI, settings=settings, **open_kw
    )
    ctx = ApplyContext(
        job=session.job,
        session=session,
        answers=answers if answers is not None else WaitingAnswers(SAVED),
        policy=harness.policy,
    )
    return await run_apply(adapter or NaukriAdapter(), ctx), session


def naukri_settings(**overrides: Any) -> Any:
    """``live`` lets the gate open the fixture's Naukri host name: the test browser's
    resolver maps that one name to the loopback fixture server and every other name
    nowhere, so nothing leaves the machine."""
    return browser_settings(live=True, confirmation_wait_ms=1_500, **overrides)


def _applies(harness: Harness) -> list[Any]:
    return harness.site.state.posts(NAUKRI_APPLY_PATH)


def _key() -> str:
    return IdempotencyKey.for_submit(MEMBER, "opp-1").value


async def test_apply_then_the_questions_from_saved_answers(harness: Harness) -> None:
    outcome, session = await _run(harness, "?qs=notice,ctc,relocate,stack")
    assert outcome.status is ApplyStatus.SUBMITTED, outcome
    posts = _applies(harness)
    assert len(posts) == 2  # the Apply click, then the drawer's answers
    sent = {a["q"]: a["a"] for a in json.loads(posts[1].body)["answers"]}
    assert sent == {NOTICE: "1 Month", CTC: "12", RELOCATE: "Yes", STACK: "Python, Go"}
    assert harness.policy.keys[_key()] is SideEffectOutcome.DONE
    assert session.submit_status is ApplyStatus.SUBMITTED
    calls = [c for c, _ in harness.events.calls]
    assert calls.count("submitted") == 1
    assert "submitted_unplanned" not in calls


async def test_an_unknown_question_is_skipped_and_kept_for_the_member(harness: Harness) -> None:
    answers = WaitingAnswers(SAVED)
    outcome, _ = await _run(harness, "?qs=notice,side", answers=answers)
    assert outcome.status is ApplyStatus.SUBMITTED, outcome
    assert "skipped 1 question" in (outcome.reason or "")
    sent = {a["q"]: a["a"] for a in json.loads(_applies(harness)[1].body)["answers"]}
    assert sent == {NOTICE: "1 Month", SIDE: None}  # skipped, never guessed (BF11)
    assert answers.waiting == [(SIDE, "Acme Careers Testbed: Backend Engineer II (Naukri)")]


async def test_no_skip_ends_the_questions_and_the_job_is_unknown(harness: Harness) -> None:
    """Without a Skip the drawer cannot be finished: it went out at Apply, so it is
    unknown for the member to check, never parked or retried (BF2, R1)."""
    outcome, session = await _run(harness, "?qs=side&noskip=1")
    assert outcome.status is ApplyStatus.UNKNOWN, outcome
    assert "no saved answer and no Skip" in (outcome.reason or "")
    assert harness.policy.keys[_key()] is SideEffectOutcome.UNCERTAIN
    assert session.submit_status is ApplyStatus.UNKNOWN
    assert len(_applies(harness)) == 1


@pytest.mark.parametrize(
    ("query", "status", "reason"),
    [
        ("?state=applied", ApplyStatus.PARKED, ParkReason.OTHER),
        ("?state=signedout", ApplyStatus.PARKED, ParkReason.SIGN_IN_REQUIRED),
        ("?state=expired", ApplyStatus.CLOSED, None),
    ],
)
async def test_the_job_page_is_checked_before_anything_is_sent(
    harness: Harness, query: str, status: ApplyStatus, reason: ParkReason | None
) -> None:
    outcome, _ = await _run(harness, query)
    assert outcome.status is status, outcome
    if reason is not None:
        assert outcome.park is not None
        assert outcome.park.reason is reason
    assert _applies(harness) == []
    assert harness.policy.keys == {}


async def test_apply_on_company_site_moves_the_job_there(harness: Harness) -> None:
    with pytest.raises(AppliesOffsite) as moved:
        await _run(harness, "?state=offsite")
    assert moved.value.url == "https://careers.globex.example/jobs/backend-engineer"
    assert _applies(harness) == []


async def test_the_sites_refusal_is_not_sent_and_waits_for_tomorrow(harness: Harness) -> None:
    """Naukri's daily limit: its apply call answers 403 and the page shows only a
    generic error. Nothing went out: the key is released and the cap refunded (R1)."""
    harness.site.state.post_json[NAUKRI_APPLY_PATH] = (
        403,
        '{"message": "Daily quota of jobs exceeded", "customErrorCode": 403009}',
    )
    outcome, session = await _run(harness, "?qs=notice")
    assert outcome.status is ApplyStatus.PARKED, outcome
    assert outcome.park is not None
    assert outcome.park.reason is ParkReason.BUDGET_EXCEEDED
    assert _key() not in harness.policy.keys
    assert session.submit_status is None
    assert "unknown" not in [c for c, _ in harness.events.calls]


async def test_naukri_applying_off_parks_without_opening_anything(harness: Harness) -> None:
    outcome, _ = await _run(harness, "?qs=notice", adapter=NaukriAdapter(lambda member: False))
    assert outcome.status is ApplyStatus.PARKED
    assert outcome.park is not None
    assert "off" in outcome.park.detail
    assert _applies(harness) == []


async def test_a_dry_run_never_presses_apply(harness: Harness) -> None:
    outcome, _ = await _run(harness, "?qs=notice", dry_run=True)
    assert outcome.status is ApplyStatus.READY, outcome
    assert _applies(harness) == []


async def test_apply_is_a_submit_control_on_naukri(harness: Harness) -> None:
    """Naukri's Apply is outside any form and says only "Apply": the gate knows it by
    its id on the site, so a plain click can never send the application."""
    session = await harness.open(
        f"{JOB}?qs=notice", host=NAUKRI_HOST, portal=PortalKind.NAUKRI, settings=naukri_settings()
    )
    out = await session.act(
        ActInput(target="css=#apply-button >> visible=true", action=ActAction.CLICK)
    )
    assert out.refused is GateRefusalCode.SUBMIT_LIKE_CONTROL
    assert _applies(harness) == []


async def test_apply_clicks_are_paced_and_counted(harness: Harness) -> None:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    meter = NaukriMeter(
        harness.policy,
        MEMBER,
        min_interval_seconds=0.0,
        min_seconds_between_applies=240.0,
        sleep=sleep,
    )
    await meter.before_apply()
    await meter.before_apply()
    assert len(waits) == 1
    assert 239.0 < waits[0] <= 240.0
    harness.limit(BudgetKind.NAUKRI_APPLICATIONS_PER_DAY, 0)
    outcome, _ = await _run(
        harness, "?qs=notice", deps=harness.deps(naukri_settings(), naukri=meter)
    )
    assert outcome.status is ApplyStatus.PARKED, outcome
    assert outcome.park is not None
    assert outcome.park.reason is ParkReason.BUDGET_EXCEEDED
    assert _applies(harness) == []


async def test_a_question_worded_please_enter_is_answered_not_skipped(harness: Harness) -> None:
    answers = WaitingAnswers(SAVED)
    outcome, _ = await _run(harness, "?qs=exp,notice", answers=answers)
    assert outcome.status is ApplyStatus.SUBMITTED, outcome
    sent = {a["q"]: a["a"] for a in json.loads(_applies(harness)[1].body)["answers"]}
    assert sent == {EXP: "4", NOTICE: "1 Month"}
    assert answers.waiting == []


async def test_the_questions_finish_even_when_the_action_budget_runs_out_after_apply(
    harness: Harness,
) -> None:
    """The application went out at Apply: a day's action budget spent right after it
    must not leave its questions half answered."""

    async def sleep(seconds: float) -> None:
        del seconds

    meter = NaukriMeter(harness.policy, MEMBER, min_interval_seconds=0.0, sleep=sleep)
    harness.limit(BudgetKind.NAUKRI_ACTIONS_PER_DAY, 2)  # the page, then the Apply click
    outcome, _ = await _run(
        harness, "?qs=notice,ctc", deps=harness.deps(naukri_settings(), naukri=meter)
    )
    assert outcome.status is ApplyStatus.SUBMITTED, outcome
    sent = {a["q"]: a["a"] for a in json.loads(_applies(harness)[1].body)["answers"]}
    assert sent == {NOTICE: "1 Month", CTC: "12"}
