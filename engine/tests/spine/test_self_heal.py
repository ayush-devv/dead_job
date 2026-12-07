"""Engine faults retry on a new engine version; parked dead postings close (plan items
2 and 3). BF6 holds: a retry only happens when the engine changed."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.jobs import JobPosting, LifecycleState, ParkInfo, ParkReason, PortalKind
from snoozehire.contracts.policy import BudgetKind
from snoozehire.contracts.resume import FactBank, Profile
from snoozehire.engine_version import current_engine_version
from snoozehire.spine import self_heal
from snoozehire.spine.self_heal import (
    ENGINE_FAULT_REASONS,
    LINKEDIN_RESERVE,
    MAX_ENGINE_RETRIES,
    heal_parked,
)
from tests.spine.harness import Harness

_V1 = "0.1.0+aaaaaaaaaaaa"
_V2 = "0.1.0+bbbbbbbbbbbb"


@pytest.fixture
def h(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
) -> Harness:
    return Harness(tmp_path, asha_config, asha_fact_bank, asha_profile)


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The installed engine version, changeable by the test."""
    current = [_V2]
    monkeypatch.setattr(self_heal, "current_engine_version", lambda: current[0])
    return current


async def _park(
    h: Harness,
    posting: JobPosting,
    reason: ParkReason,
    *,
    version: str | None,
    detail: str = "no Next or Submit control",
    step: str = "fill",
) -> str:
    opp = await h.eligible(posting)
    info = ParkInfo(reason=reason, detail=detail, step=step, engine_version=version)
    await h.store.park("asha", opp.id, info)
    return opp.id


def _posting(sample: JobPosting, n: int) -> JobPosting:
    """Another job: its own title, URL, source and requisition (no merge with the sample)."""
    job_id = f"backend-{n + 100}"
    route = sample.apply_route.model_copy(update={"url": f"http://127.0.0.1:8000/jobs/{job_id}"})
    refs = [r.model_copy(update={"source_job_id": job_id}) for r in sample.source_refs]
    return sample.model_copy(
        update={
            "title": f"Backend Engineer {n}",
            "apply_route": route,
            "source_refs": refs,
            "requisition_id": f"TB-{n + 100:04d}",
        }
    )


def test_the_engine_version_is_stable_and_names_the_package() -> None:
    version = current_engine_version()
    assert version == current_engine_version()
    assert "+" in version
    assert len(version.rsplit("+", 1)[1]) == 12


@pytest.mark.parametrize("reason", sorted(ENGINE_FAULT_REASONS))
async def test_an_engine_fault_from_an_older_engine_is_retried(
    h: Harness, sample_posting: JobPosting, engine: list[str], reason: ParkReason
) -> None:
    job = await _park(h, sample_posting, reason, version=_V1)

    assert await heal_parked(h.services(), "asha") == [job]
    after = await h.state(job)
    assert after.parked is None
    assert after.next_action is not None
    assert "engine changed" in after.next_action


async def test_a_park_with_no_recorded_version_counts_as_older(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    job = await _park(h, sample_posting, ParkReason.STUCK, version=None)

    assert await heal_parked(h.services(), "asha") == [job]
    # it parks again under the current engine: it waits for the next one (BF6)
    await h.store.park(
        "asha", job, ParkInfo(reason=ParkReason.STUCK, detail="x", engine_version=_V2)
    )
    assert await heal_parked(h.services(), "asha") == []
    assert (await h.state(job)).parked is not None


async def test_a_park_under_the_current_engine_stays(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    job = await _park(h, sample_posting, ParkReason.SELECTOR_BROKEN, version=_V2)

    assert await heal_parked(h.services(), "asha") == []
    assert (await h.state(job)).parked is not None


async def test_an_unstamped_repark_is_not_retried_twice_on_one_engine(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    job = await _park(h, sample_posting, ParkReason.LOW_CONFIDENCE, version=None)
    assert await heal_parked(h.services(), "asha") == [job]
    await h.store.park("asha", job, ParkInfo(reason=ParkReason.LOW_CONFIDENCE, detail="x"))

    assert await heal_parked(h.services(), "asha") == []


async def test_retries_stop_after_the_days_cap_and_resume_the_next_day(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    job = await _park(h, sample_posting, ParkReason.STUCK, version="0.1.0+000000000000")
    for n in range(MAX_ENGINE_RETRIES):
        engine[0] = f"0.1.0+{n + 1:012d}"
        assert await heal_parked(h.services(), "asha") == [job]
        after = await h.state(job)
        assert after.next_action is not None
        assert f"retry {n + 1} of {MAX_ENGINE_RETRIES} today" in after.next_action
        info = ParkInfo(reason=ParkReason.STUCK, detail="x", engine_version=engine[0])
        await h.store.park("asha", job, info)

    engine[0] = "0.1.0+ffffffffffff"
    assert await heal_parked(h.services(), "asha") == []
    assert (await h.state(job)).parked is not None

    # a new day: the new engine gets its retry, and the day's count starts again
    h.clock.now = h.clock.now + timedelta(days=1)
    assert await heal_parked(h.services(), "asha") == [job]
    after = await h.state(job)
    assert after.next_action is not None
    assert f"retry 1 of {MAX_ENGINE_RETRIES} today" in after.next_action


async def test_a_new_day_never_retries_twice_on_one_engine(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    job = await _park(h, sample_posting, ParkReason.STUCK, version=_V1)
    assert await heal_parked(h.services(), "asha") == [job]
    await h.store.park(
        "asha", job, ParkInfo(reason=ParkReason.STUCK, detail="x", engine_version=_V2)
    )
    h.clock.now = h.clock.now + timedelta(days=1)

    assert await heal_parked(h.services(), "asha") == []  # BF6: the engine is the same


async def test_a_cap_used_up_before_it_was_daily_is_retried(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    job = await _park(h, sample_posting, ParkReason.STUCK, version=_V1)
    path = h.services().data_root / "asha" / "engine_retries.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({job: {"count": MAX_ENGINE_RETRIES, "last_version": _V1}}), "utf-8")

    assert await heal_parked(h.services(), "asha") == [job]
    saved = json.loads(path.read_text("utf-8"))[job]
    assert saved["count"] == 1
    assert saved["day"] == h.clock.now.date().isoformat()


@pytest.mark.parametrize(
    "reason",
    [
        ParkReason.UNCONFIRMED_SUBMIT,
        ParkReason.CAPTCHA,
        ParkReason.BOT_WALL,
        ParkReason.SIGN_IN_REQUIRED,
        ParkReason.NEEDS_CODE,
        ParkReason.SITE_NOT_ALLOWED,
        ParkReason.BUDGET_EXCEEDED,
        ParkReason.SCAM_SUSPECTED,
        ParkReason.NEEDS_ANSWER,
        ParkReason.OTHER,
    ],
)
async def test_member_parks_are_never_retried(
    h: Harness, sample_posting: JobPosting, engine: list[str], reason: ParkReason
) -> None:
    job = await _park(h, sample_posting, reason, version=_V1)

    assert await heal_parked(h.services(), "asha") == []
    assert (await h.state(job)).parked is not None


async def test_the_held_submit_and_collector_parks_stay(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    held = await _park(
        h,
        _posting(sample_posting, 1),
        ParkReason.OTHER,
        version=None,
        detail="ready to submit; automatic submit is switched off (H6): page not found",
    )
    collected = await _park(
        h,
        _posting(sample_posting, 2),
        ParkReason.LOW_CONFIDENCE,
        version=None,
        detail="job link not found in the post",
        step="collector",
    )

    assert await heal_parked(h.services(), "asha") == []
    assert (await h.state(held)).parked is not None
    assert (await h.state(collected)).parked is not None


async def test_a_parked_dead_posting_closes(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    job = await _park(
        h, sample_posting, ParkReason.OTHER, version=_V2, detail="This job has expired."
    )

    assert await heal_parked(h.services(), "asha") == [job]
    after = await h.state(job)
    assert after.state is LifecycleState.SCREENED_CLOSED
    assert after.parked is None
    assert any(e.action == "apply.dead_posting.closed" for e in h.audit.events)


async def test_form_text_in_a_park_does_not_close(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    job = await _park(
        h,
        sample_posting,
        ParkReason.LOW_CONFIDENCE,
        version=_V2,
        detail="not sure how to answer: Expired documents are not accepted",
    )

    assert await heal_parked(h.services(), "asha") == []
    after = await h.state(job)
    assert after.state is LifecycleState.SCREENED_ELIGIBLE
    assert after.parked is not None


def _on(sample: JobPosting, n: int, portal: PortalKind) -> JobPosting:
    route = sample.apply_route.model_copy(update={"portal": portal})
    return _posting(sample, n).model_copy(update={"apply_route": route})


async def test_one_canary_per_portal_and_a_failed_canary_holds_the_portal(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    first = await _park(
        h, _on(sample_posting, 1, PortalKind.GREENHOUSE), ParkReason.STUCK, version=_V1
    )
    second = await _park(
        h, _on(sample_posting, 2, PortalKind.GREENHOUSE), ParkReason.STUCK, version=_V1
    )
    other = await _park(h, _on(sample_posting, 3, PortalKind.LEVER), ParkReason.STUCK, version=_V1)

    settled = await heal_parked(h.services(), "asha")
    assert other in settled
    assert len(settled) == 2  # one job per portal
    canary = first if first in settled else second
    waiting = second if canary == first else first

    # the canary fails again on the new engine: the portal's other job waits
    info = ParkInfo(reason=ParkReason.SELECTOR_BROKEN, detail="x", engine_version=_V2)
    await h.store.park("asha", canary, info)
    assert await heal_parked(h.services(), "asha") == []
    assert (await h.state(waiting)).parked is not None

    # a newer engine tries the portal again
    engine[0] = "0.1.0+cccccccccccc"
    assert len(await heal_parked(h.services(), "asha")) == 1


async def test_a_canary_that_went_through_lets_the_next_job_run(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    jobs = [
        await _park(h, _on(sample_posting, n, PortalKind.GREENHOUSE), ParkReason.STUCK, version=_V1)
        for n in (1, 2)
    ]
    [canary] = await heal_parked(h.services(), "asha")
    # the canary has not run yet: the portal's other job waits for its result
    assert await heal_parked(h.services(), "asha") == []
    # the canary went through on the new engine: the next job is retried
    for state in (LifecycleState.PREPARED, LifecycleState.SUBMITTED):
        await h.store.transition("asha", canary, state, reason="test", actor="engine")
    [following] = await heal_parked(h.services(), "asha")
    assert {canary, following} == set(jobs)


_BUDGET_PARK = (
    "retried 4 times; last error: linkedin_budget_exhausted: LinkedIn daily action budget "
    "exhausted: linkedin_actions_per_day: used 400 of 400"
)


async def test_a_daily_budget_park_waits_for_the_next_day(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    """Seen live: LinkedIn jobs parked for good when the daily action budget ran out."""
    opp = await h.eligible(sample_posting)
    parked_at = h.clock.now
    info = ParkInfo(reason=ParkReason.OTHER, detail=_BUDGET_PARK, step="apply", parked_at=parked_at)
    await h.store.park("asha", opp.id, info)

    assert await heal_parked(h.services(), "asha") == []  # same day: the budget is still spent
    h.clock.now = parked_at + timedelta(days=1)
    assert await heal_parked(h.services(), "asha") == [opp.id]
    assert (await h.state(opp.id)).parked is None


async def test_other_bf9_parks_are_not_retried_as_budgets(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    opp = await h.eligible(sample_posting)
    detail = "retried 4 times; last error: adapter_error: navigation failed"
    await h.store.park(
        "asha", opp.id, ParkInfo(reason=ParkReason.OTHER, detail=detail, parked_at=h.clock.now)
    )
    h.clock.now = h.clock.now + timedelta(days=1)
    assert await heal_parked(h.services(), "asha") == []


@pytest.mark.parametrize(
    "detail",
    [
        # seen live, written by the apply run (its own words)
        "Unverified report from the apply run (page text, not checked): Apply link leads to "
        "careers.example.org, which is not in allowed_hosts. The browser refused the navigation.",
        "Unverified report from the apply run (page text, not checked): The link redirects to "
        "www.example.com, which is not an allowed host.",
        "link to jobs.example.net is not pinned",
    ],
)
async def test_a_site_the_browser_refused_is_not_retried_on_a_new_engine(
    h: Harness, sample_posting: JobPosting, engine: list[str], detail: str
) -> None:
    # Seen live: such parks were labelled low_confidence and retried on every install;
    # a new engine opens the same site no more than the old one did.
    job = await _park(h, sample_posting, ParkReason.LOW_CONFIDENCE, version=_V1, detail=detail)

    assert await heal_parked(h.services(), "asha") == []
    assert (await h.state(job)).parked is not None


async def test_an_engine_fault_naming_a_refused_host_is_not_retried(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    opp = await h.eligible(sample_posting)
    info = ParkInfo(
        reason=ParkReason.STUCK, detail="x", engine_version=_V1, host="apply.example.org"
    )
    await h.store.park("asha", opp.id, info)

    assert await heal_parked(h.services(), "asha") == []


_LINKEDIN_USED = ("asha", BudgetKind.LINKEDIN_ACTIONS_PER_DAY, None)


def _linkedin_used(h: Harness, share: float) -> float:
    """Spend ``share`` of the member's daily LinkedIn action budget; returns it."""
    cap = float(h.services().config.get("asha").caps.linkedin_actions_per_day)
    h.policy.limits[BudgetKind.LINKEDIN_ACTIONS_PER_DAY] = cap
    h.policy.used[_LINKEDIN_USED] = cap * share
    return cap * share


async def test_linkedin_jobs_wait_while_the_days_linkedin_budget_is_low(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    # Seen live: retries on every install used up 600 of 600 LinkedIn actions by noon.
    linkedin = await _park(
        h, _on(sample_posting, 1, PortalKind.LINKEDIN), ParkReason.STUCK, version=_V1
    )
    other = await _park(h, _on(sample_posting, 2, PortalKind.LEVER), ParkReason.STUCK, version=_V1)
    used = _linkedin_used(h, 1 - LINKEDIN_RESERVE + 0.05)

    assert await heal_parked(h.services(), "asha") == [other]
    assert (await h.state(linkedin)).parked is not None
    assert h.policy.used[_LINKEDIN_USED] == used  # a dry check: nothing charged

    _linkedin_used(h, 0.5)  # enough left: the retry goes ahead
    assert await heal_parked(h.services(), "asha") == [linkedin]


async def test_a_daily_budget_park_waits_while_today_s_linkedin_budget_is_low(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    posting = _on(sample_posting, 1, PortalKind.LINKEDIN)
    opp = await h.eligible(posting)
    info = ParkInfo(reason=ParkReason.OTHER, detail=_BUDGET_PARK, step="apply")
    await h.store.park("asha", opp.id, info.model_copy(update={"parked_at": h.clock.now}))
    h.clock.now = h.clock.now + timedelta(days=1)
    _linkedin_used(h, 0.9)

    assert await heal_parked(h.services(), "asha") == []

    _linkedin_used(h, 0.0)
    assert await heal_parked(h.services(), "asha") == [opp.id]


async def test_a_hard_stop_the_rules_no_longer_make_is_retried(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    """Seen live: an experience question about payment systems parked as a suspected
    scam. The engine's own hard stop on a label the rules now pass is retried; one they
    still stop on, and a model's report, stay."""
    question = "Do you have experience building or integrating payment systems?"
    cleared = await _park(
        h,
        _posting(sample_posting, 1),
        ParkReason.SCAM_SUSPECTED,
        version=_V2,
        detail=f"sensitive field: {question}",
    )
    still = await _park(
        h,
        _posting(sample_posting, 2),
        ParkReason.SCAM_SUSPECTED,
        version=_V2,
        detail="sensitive field: Card number",
    )
    reported = await _park(
        h,
        _posting(sample_posting, 3),
        ParkReason.SENSITIVE_FIELD,
        version=_V2,
        detail=f"Unverified report from the apply run: sensitive field: {question}",
    )

    assert await heal_parked(h.services(), "asha") == [cleared]
    assert (await h.state(cleared)).parked is None
    assert (await h.state(still)).parked is not None
    assert (await h.state(reported)).parked is not None


async def test_a_bot_check_parked_as_a_site_to_allow_becomes_a_bot_wall(
    h: Harness, sample_posting: JobPosting, engine: list[str]
) -> None:
    """Seen live: validate.perfdrive.com (a bot check) parked as site_not_allowed, which
    nothing retries. It is re-parked as a bot wall for the cool-down; a real site to
    allow stays."""
    wall = await _posting_parked_on(h, _posting(sample_posting, 1), "validate.perfdrive.com")
    site = await _posting_parked_on(h, _posting(sample_posting, 2), "login.example-idp.com")

    assert await heal_parked(h.services(), "asha") == [wall]
    after = await h.state(wall)
    assert after.parked is not None
    assert after.parked.reason is ParkReason.BOT_WALL
    assert after.parked.host is None
    kept = await h.state(site)
    assert kept.parked is not None
    assert kept.parked.reason is ParkReason.SITE_NOT_ALLOWED


async def _posting_parked_on(h: Harness, posting: JobPosting, host: str) -> str:
    opp = await h.eligible(posting)
    info = ParkInfo(
        reason=ParkReason.SITE_NOT_ALLOWED, detail=f"leads to {host}", step="apply", host=host
    )
    await h.store.park("asha", opp.id, info)
    return opp.id
