"""The screener end to end, and the A8 history rules."""

from __future__ import annotations

from datetime import timedelta

import pytest

from snoozehire.contracts.config import (
    LocationConfig,
    RemoteMode,
    RoleFamily,
    ScreeningConfig,
    SnoozeHireConfig,
    UnknownLocationPolicy,
)
from snoozehire.contracts.jobs import (
    LifecycleState,
    Observation,
    ObservationKind,
    Opportunity,
    ParkReason,
    Salary,
    ScreenCode,
    ScreeningDecision,
    WorkMode,
)
from snoozehire.contracts.resume import FactBank, JdExtraction, Level, Profile
from snoozehire.screening import ApplicationHistory, Screener
from snoozehire.screening.history import PRIOR_APPLIED_AT, role_key
from snoozehire.screening.screener import CLOSED_EXTRA
from tests.discovery.helpers import NOW, make_opportunity, make_posting


@pytest.fixture
def screener(
    asha_config: SnoozeHireConfig, asha_profile: Profile, asha_fact_bank: FactBank
) -> Screener:
    return Screener(asha_config, profile=asha_profile, fact_bank=asha_fact_bank)


def _codes(decision: ScreeningDecision) -> set[ScreenCode]:
    return {r.code for r in decision.reasons}


def _with(config: SnoozeHireConfig, **screening: object) -> SnoozeHireConfig:
    data = config.screening.model_dump()
    data.update(screening)
    return config.model_copy(update={"screening": ScreeningConfig.model_validate(data)})


# --------------------------------------------------------------------------- eligible


def test_good_posting_is_eligible(screener: Screener) -> None:
    decision = screener.screen(make_posting(), now=NOW)
    assert decision.eligible
    assert decision.outcome is LifecycleState.SCREENED_ELIGIBLE
    assert _codes(decision) == {ScreenCode.OK}
    assert decision.stack_match is not None
    assert decision.stack_match >= 0.5
    assert decision.park is None
    assert "Pune" in decision.reasons[0].detail


def test_every_failing_rule_is_reported(screener: Screener) -> None:
    posting = make_posting(
        title="Sales Manager",
        locations=["Mumbai, India"],
        description="Fluent German required. Registration fee applies. " * 3,
    )
    decision = screener.screen(posting, now=NOW)
    assert not decision.eligible
    assert decision.outcome is LifecycleState.SCREENED_SKIPPED
    assert {ScreenCode.ROLE_FAMILY, ScreenCode.LOCATION, ScreenCode.LANGUAGE, ScreenCode.SCAM} <= (
        _codes(decision)
    )
    assert all(r.detail for r in decision.reasons)


def test_role_family_not_in_list(asha_config: SnoozeHireConfig, asha_fact_bank: FactBank) -> None:
    cfg = _with(asha_config, role_families=[RoleFamily.FRONTEND])
    decision = Screener(cfg, fact_bank=asha_fact_bank).screen(make_posting(), now=NOW)
    assert _codes(decision) == {ScreenCode.ROLE_FAMILY}


def test_level_rule(asha_config: SnoozeHireConfig, asha_fact_bank: FactBank) -> None:
    cfg = _with(asha_config, levels=[Level.SDE_1])
    screener = Screener(cfg, fact_bank=asha_fact_bank)
    assert _codes(screener.screen(make_posting(), now=NOW)) == {ScreenCode.LEVEL}
    unknown = make_posting(title="Backend Engineer")
    assert screener.screen(unknown, now=NOW).eligible  # unknown level is not judged


def test_years_rule(asha_config: SnoozeHireConfig, asha_fact_bank: FactBank) -> None:
    cfg = _with(asha_config, years_ceiling=1)
    screener = Screener(cfg, fact_bank=asha_fact_bank)
    assert ScreenCode.YEARS in _codes(screener.screen(make_posting(), now=NOW))
    no_ceiling = Screener(asha_config, fact_bank=asha_fact_bank)
    assert no_ceiling.screen(make_posting(), now=NOW).eligible


def test_stack_match_rule(screener: Screener) -> None:
    jd = "Requirements:\n- Java, Spring Boot, Kotlin and AWS\n" + "Build things. " * 10
    decision = screener.screen(make_posting(description=jd), now=NOW)
    assert ScreenCode.STACK_MATCH in _codes(decision)
    assert decision.stack_match == 0.0


def test_stack_match_uses_jd_extraction(screener: Screener) -> None:
    jd = JdExtraction(
        title="Backend Engineer II", company="Acme", required_skills=["Rust", "Elixir"]
    )
    decision = screener.screen(make_posting(), jd=jd, now=NOW)
    assert ScreenCode.STACK_MATCH in _codes(decision)


def test_one_named_skill_is_too_little_to_skip_on(screener: Screener) -> None:
    """Seen live: "tech match 0% (missing system design)", from the one skill the JD
    named, skipped a job. One named skill is too thin a signal to skip on."""
    jd = JdExtraction(title="Software Engineer", company="Acme", required_skills=["Rust"])
    decision = screener.screen(make_posting(), jd=jd, now=NOW)
    assert ScreenCode.STACK_MATCH not in _codes(decision)
    assert decision.eligible


def test_no_fact_bank_skips_stack_rule(asha_config: SnoozeHireConfig) -> None:
    decision = Screener(asha_config).screen(make_posting(), now=NOW)
    assert decision.eligible
    assert decision.stack_match is None
    assert "no fact bank" in decision.reasons[0].detail


def test_pay_floor_rule(asha_config: SnoozeHireConfig, asha_fact_bank: FactBank) -> None:
    high_floor = _with(asha_config, pay_floor=Salary(min_amount=5_000_000, currency="INR"))
    decision = Screener(high_floor, fact_bank=asha_fact_bank).screen(make_posting(), now=NOW)
    assert _codes(decision) == {ScreenCode.SALARY}
    low_floor = _with(asha_config, pay_floor=Salary(min_amount=2_000_000, currency="INR"))
    assert Screener(low_floor, fact_bank=asha_fact_bank).screen(make_posting(), now=NOW).eligible


def test_blocklist_bad_words_clearance_title(
    asha_config: SnoozeHireConfig, asha_fact_bank: FactBank
) -> None:
    cfg = _with(
        asha_config,
        company_blocklist=["acme careers testbed"],
        bad_words=["friendly"],
        title_exclude=["II"],
    )
    jd = make_posting(description=make_posting().description + "\nSecurity clearance required.")
    codes = _codes(Screener(cfg, fact_bank=asha_fact_bank).screen(jd, now=NOW))
    assert {
        ScreenCode.BLOCKLIST,
        ScreenCode.BAD_WORDS,
        ScreenCode.TITLE_EXCLUDE,
        ScreenCode.CLEARANCE,
    } <= codes
    allow = _with(asha_config, allow_clearance_required=True)
    assert Screener(allow, fact_bank=asha_fact_bank).screen(jd, now=NOW).eligible


def test_language_rule(screener: Screener) -> None:
    german = (
        "Wir suchen eine erfahrene Softwareentwicklerin für unser Team in Pune. Sie entwickeln "
        "zuverlässige Dienste mit Python und PostgreSQL und arbeiten eng mit dem Produktteam."
    )
    decision = screener.screen(make_posting(description=german), now=NOW)
    assert ScreenCode.LANGUAGE in _codes(decision)
    tagged = make_posting(description_language="fr")
    assert ScreenCode.LANGUAGE in _codes(screener.screen(tagged, now=NOW))


def test_work_authorization_rule(screener: Screener, asha_config: SnoozeHireConfig) -> None:
    cfg = asha_config.model_copy(
        update={"locations": LocationConfig(cities=["Pune", "London"], countries=["IN", "GB"])}
    )
    strict = Screener(cfg, profile=screener.profile, fact_bank=screener.fact_bank)
    decision = strict.screen(make_posting(locations=["London, United Kingdom"]), now=NOW)
    assert _codes(decision) == {ScreenCode.WORK_AUTHORIZATION}
    assert strict.screen(make_posting(), now=NOW).eligible


def test_remote_rule(screener: Screener) -> None:
    us_remote = make_posting(locations=["Remote, US"], work_mode=WorkMode.REMOTE)
    assert _codes(screener.screen(us_remote, now=NOW)) == {ScreenCode.REMOTE}
    in_remote = make_posting(locations=["India (Remote)"])
    assert screener.screen(in_remote, now=NOW).eligible


# --------------------------------------------------------------------------- LOC5, closed


def test_loc5_unknown_location_parks(screener: Screener) -> None:
    posting = make_posting(locations=[], description="Python and FastAPI. " * 10)
    decision = screener.screen(posting, now=NOW)
    assert not decision.eligible
    assert decision.outcome is LifecycleState.SCREENED_SKIPPED
    assert _codes(decision) == {ScreenCode.LOCATION_UNKNOWN}
    assert decision.park is not None
    assert decision.park.reason is ParkReason.LOCATION_UNKNOWN
    assert decision.park.step == "screening"


def test_loc5_skip_policy_does_not_park(asha_config: SnoozeHireConfig) -> None:
    cfg = asha_config.model_copy(
        update={
            "locations": LocationConfig(
                cities=["Pune"], unknown_location=UnknownLocationPolicy.SKIP
            )
        }
    )
    posting = make_posting(locations=[], description="Python services. " * 10)
    decision = Screener(cfg).screen(posting, now=NOW)
    assert not decision.eligible
    assert {r.code for r in decision.reasons} == {ScreenCode.LOCATION_UNKNOWN}
    assert decision.park is None


def test_loc5_location_from_jd_makes_it_eligible(screener: Screener) -> None:
    posting = make_posting(locations=[])  # the JD says "in Pune"
    decision = screener.screen(posting, now=NOW)
    assert decision.eligible
    assert "LOC5" in decision.reasons[0].detail


def test_unknown_location_with_other_failures_is_not_parked(screener: Screener) -> None:
    posting = make_posting(title="Recruiter", locations=[], description="We hire people.")
    decision = screener.screen(posting, now=NOW)
    assert decision.park is None
    assert {ScreenCode.ROLE_FAMILY, ScreenCode.LOCATION_UNKNOWN} <= _codes(decision)


def test_closed_posting(screener: Screener) -> None:
    decision = screener.screen(make_posting(extras={CLOSED_EXTRA: "true"}), now=NOW)
    assert decision.outcome is LifecycleState.SCREENED_CLOSED
    assert _codes(decision) == {ScreenCode.CLOSED}


def test_missing_jd_is_noted(screener: Screener) -> None:
    decision = screener.screen(make_posting(description=""), now=NOW)
    assert decision.eligible
    assert "JD not available" in decision.reasons[0].detail


# --------------------------------------------------------------------------- BF20


def test_observations_never_change_eligibility(screener: Screener) -> None:
    ghost = [
        Observation(kind=ObservationKind.GHOST_SUSPECTED, detail="listed for 90 days"),
        Observation(kind=ObservationKind.REPOST, detail="reposted"),
    ]
    with_obs = screener.screen(make_posting(), observations=ghost, now=NOW)
    without = screener.screen(make_posting(), now=NOW)
    assert with_obs.eligible == without.eligible
    assert with_obs.reasons == without.reasons
    assert [o.kind for o in with_obs.observations] == [o.kind for o in ghost]


# --------------------------------------------------------------------------- prescreen


def test_prescreen_card_rules(screener: Screener) -> None:
    card = make_posting(description="")
    assert screener.prescreen(card, now=NOW).keep
    wrong_city = make_posting(locations=["Chennai, India"], description="")
    verdict = screener.prescreen(wrong_city, now=NOW)
    assert not verdict.keep
    assert {r.code for r in verdict.reasons} == {ScreenCode.LOCATION}
    recruiter = make_posting(title="Talent Acquisition Partner", description="")
    assert not screener.prescreen(recruiter, now=NOW).keep
    unknown = make_posting(locations=[], description="")
    assert screener.prescreen(unknown, now=NOW).keep  # the JD may say where


# --------------------------------------------------------------------------- A8 history


def _applied(
    title: str,
    *,
    days_ago: int,
    state: LifecycleState = LifecycleState.SUBMITTED,
    opp_id: str = "old",
    job_id: str = "old-job",
    requisition: str | None = None,
) -> Opportunity:
    posting = make_posting(title=title, job_id=job_id, requisition_id=requisition)
    when = NOW - timedelta(days=days_ago)
    return make_opportunity(
        posting,
        opp_id=opp_id,
        state=state,
        applied_at=when,
        last_signal_at=when if state is LifecycleState.REJECTED else None,
    )


def test_role_key_ignores_word_order() -> None:
    assert role_key("Senior Backend Engineer") == role_key("Backend Engineer (Senior)")
    assert role_key("Backend Engineer II") != role_key("Backend Engineer III")


def test_already_applied(screener: Screener) -> None:
    history = ApplicationHistory.from_opportunities([_applied("Backend Engineer II", days_ago=200)])
    decision = screener.screen(make_posting(job_id="new-job"), history=history, now=NOW)
    assert _codes(decision) == {ScreenCode.ALREADY_APPLIED}


def test_cooldown_after_applying_or_rejection(screener: Screener) -> None:
    recent = _applied("Backend Engineer II", days_ago=30, requisition="R-1")
    history = ApplicationHistory.from_opportunities([recent])
    posting = make_posting(job_id="new-job", requisition_id="R-2")
    assert _codes(screener.screen(posting, history=history, now=NOW)) == {ScreenCode.COOLDOWN}
    old = _applied("Backend Engineer II", days_ago=120, requisition="R-1")
    expired = ApplicationHistory.from_opportunities([old])
    assert screener.screen(posting, history=expired, now=NOW).eligible
    rejected = _applied(
        "Backend Engineer II", days_ago=120, state=LifecycleState.REJECTED, requisition="R-1"
    )
    rejected = rejected.model_copy(update={"last_signal_at": NOW - timedelta(days=10)})
    history_rejected = ApplicationHistory.from_opportunities([rejected])
    decision = screener.screen(posting, history=history_rejected, now=NOW)
    assert _codes(decision) == {ScreenCode.COOLDOWN}
    assert "rejected" in decision.reasons[0].detail


def test_cooldown_disabled_with_zero_days(
    asha_config: SnoozeHireConfig, asha_fact_bank: FactBank
) -> None:
    caps = asha_config.caps.model_copy(update={"reapply_cooldown_days": 0})
    cfg = asha_config.model_copy(update={"caps": caps})
    history = ApplicationHistory.from_opportunities(
        [_applied("Backend Engineer II", days_ago=5, requisition="R-1")]
    )
    posting = make_posting(job_id="new", requisition_id="R-2")
    assert (
        Screener(cfg, fact_bank=asha_fact_bank).screen(posting, history=history, now=NOW).eligible
    )


def test_company_cap_counts_active_and_queued(screener: Screener) -> None:
    history = ApplicationHistory.from_opportunities(
        [
            _applied("Frontend Engineer", days_ago=10, opp_id="a", job_id="a"),
            make_opportunity(
                make_posting(title="Platform Engineer", job_id="b"),
                opp_id="b",
                state=LifecycleState.SCREENED_ELIGIBLE,
            ),
        ]
    )
    decision = screener.screen(make_posting(job_id="c"), history=history, now=NOW)
    assert _codes(decision) == {ScreenCode.COMPANY_CAP}


def test_company_cap_ignores_closed_and_old(screener: Screener) -> None:
    history = ApplicationHistory.from_opportunities(
        [
            _applied(
                "Frontend Engineer",
                days_ago=10,
                opp_id="a",
                job_id="a",
                state=LifecycleState.WITHDRAWN,
            ),
            _applied("Platform Engineer", days_ago=200, opp_id="b", job_id="b"),
        ]
    )
    assert screener.screen(make_posting(job_id="c"), history=history, now=NOW).eligible


def test_history_add_counts_within_a_batch(screener: Screener) -> None:
    history = ApplicationHistory()
    for index in range(2):
        opp = make_opportunity(
            make_posting(title=f"Engineer {index}", job_id=f"e{index}"),
            opp_id=f"e{index}",
            state=LifecycleState.SCREENED_ELIGIBLE,
        )
        history.add(opp)
    decision = screener.screen(make_posting(job_id="third"), history=history, now=NOW)
    assert ScreenCode.COMPANY_CAP in _codes(decision)


def test_exclude_id_never_counts_itself(screener: Screener) -> None:
    opp = make_opportunity(make_posting(), opp_id="self", state=LifecycleState.SCREENED_ELIGIBLE)
    history = ApplicationHistory.from_opportunities([opp])
    decision = screener.screen(opp.posting, history=history, now=NOW, exclude_id="self")
    assert decision.eligible


def test_prior_history_date_is_used(screener: Screener) -> None:
    """ON10 imports carry the real date; it beats the import time (A8)."""
    prior = make_posting(
        title="Backend Engineer II",
        job_id="prior-1",
        requisition_id="P-1",
        extras={PRIOR_APPLIED_AT: (NOW - timedelta(days=200)).date().isoformat()},
    )
    imported = make_opportunity(
        prior, opp_id="prior", state=LifecycleState.SUBMITTED, applied_at=NOW
    )
    history = ApplicationHistory.from_opportunities([imported])
    posting = make_posting(job_id="new", requisition_id="P-2")
    assert screener.screen(posting, history=history, now=NOW).eligible


def test_remote_anywhere_config(asha_config: SnoozeHireConfig) -> None:
    cfg = asha_config.model_copy(
        update={"locations": LocationConfig(cities=["Pune"], remote=RemoteMode.ANYWHERE)}
    )
    decision = Screener(cfg).screen(make_posting(locations=["Remote"]), now=NOW)
    assert decision.eligible
