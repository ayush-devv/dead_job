"""Contract tests for jobs, identity (X8) and the lifecycle (E2)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from snoozehire.contracts.jobs import (
    LIFECYCLE_TRANSITIONS,
    POST_SUBMIT_STATES,
    SUBMITTED_STATES,
    TERMINAL_STATES,
    IdentityKey,
    JobPosting,
    LifecycleState,
    Location,
    Opportunity,
    OpportunityStore,
    ParkInfo,
    ParkReason,
    Salary,
    SalaryInterval,
    ScreenCode,
    ScreeningDecision,
    ScreeningReason,
    SourceKind,
    SourceRef,
    can_transition,
    normalize_company,
    normalize_title,
)

S = LifecycleState


def _posting(**overrides: object) -> JobPosting:
    data: dict[str, object] = {
        "title": "Sr. SDE II",
        "company": "Acme Pvt. Ltd.",
        "source_refs": [SourceRef(source=SourceKind.LINKEDIN_SEARCH, source_job_id="L-1")],
    }
    data.update(overrides)
    return JobPosting.model_validate(data)


class TestNormalisation:
    def test_company_suffixes_and_case(self) -> None:
        assert normalize_company("Acme Pvt. Ltd.") == "acme"
        assert normalize_company("ACME Private Limited") == "acme"
        assert normalize_company("Acme, Inc.") == "acme"
        assert normalize_company("Société Générale") == "societe generale"

    def test_company_keeps_single_word(self) -> None:
        assert normalize_company("Limited") == "limited"

    def test_title_abbreviations_and_levels(self) -> None:
        assert normalize_title("Sr. SDE II") == "senior software development engineer 2"
        assert normalize_title("Senior Software Development Engineer 2") == (
            "senior software development engineer 2"
        )
        assert normalize_title("Backend Engineer") == normalize_title("back-end engineer")


class TestIdentityKey:
    def test_same_job_from_two_sources_matches(self) -> None:
        linkedin = _posting().identity()
        company_page = _posting(
            title="Senior Software Development Engineer 2",
            company="ACME Private Limited",
            source_refs=[SourceRef(source=SourceKind.COMPANY_PAGE, source_job_id="C-9")],
        ).identity()
        assert linkedin.matches(company_page)

    def test_shared_source_id_matches_even_if_title_changed(self) -> None:
        a = _posting(title="Backend Engineer").identity()
        b = _posting(title="Platform Engineer").identity()
        assert a.matches(b)

    def test_different_requisitions_do_not_match(self) -> None:
        a = _posting(
            requisition_id="R-1",
            source_refs=[SourceRef(source=SourceKind.JOBSPY, source_job_id="x")],
        ).identity()
        b = _posting(
            requisition_id="R-2",
            source_refs=[SourceRef(source=SourceKind.JOBSPY, source_job_id="y")],
        ).identity()
        assert not a.matches(b)

    def test_different_company_never_matches(self) -> None:
        a = _posting().identity()
        b = _posting(company="Other Corp").identity()
        assert not a.matches(b)

    def test_key_is_hashable_and_stable(self) -> None:
        key = _posting(requisition_id=" R-7 ").identity()
        assert key.primary == "acme|senior software development engineer 2|r-7"
        assert key == IdentityKey.from_posting(_posting(requisition_id="r-7"))
        assert len({key, IdentityKey.from_posting(_posting(requisition_id="r-7"))}) == 1


class TestLifecycle:
    def test_every_state_has_transitions(self) -> None:
        assert set(LIFECYCLE_TRANSITIONS) == set(LifecycleState)

    @pytest.mark.parametrize(
        ("current", "target"),
        [
            (S.DISCOVERED, S.SCREENED_ELIGIBLE),
            (S.SCREENED_ELIGIBLE, S.PREPARED),
            (S.PREPARED, S.SUBMITTED),
            (S.PREPARED, S.UNKNOWN),
            (S.PREPARED, S.SUBMITTED_UNPLANNED),
            (S.UNKNOWN, S.SUBMITTED),
            (S.UNKNOWN, S.PREPARED),
            (S.SUBMITTED, S.INTERVIEW),
            (S.INTERVIEW, S.ASSESSMENT),
            (S.GHOSTED, S.INTERVIEW),
            (S.OFFER, S.WITHDRAWN),
        ],
    )
    def test_allowed(self, current: LifecycleState, target: LifecycleState) -> None:
        assert can_transition(current, target)

    @pytest.mark.parametrize(
        ("current", "target"),
        [
            (S.DISCOVERED, S.SUBMITTED),
            (S.SCREENED_SKIPPED, S.SUBMITTED),
            (S.SUBMITTED, S.PREPARED),
            (S.SUBMITTED, S.SUBMITTED),
            (S.REJECTED, S.INTERVIEW),
            (S.WITHDRAWN, S.DISCOVERED),
        ],
    )
    def test_refused(self, current: LifecycleState, target: LifecycleState) -> None:
        assert not can_transition(current, target)

    def test_submitted_states_never_go_back_before_submit(self) -> None:
        for state in POST_SUBMIT_STATES:
            for target in LIFECYCLE_TRANSITIONS[state]:
                assert target in POST_SUBMIT_STATES, (state, target)
                assert target not in SUBMITTED_STATES, (state, target)

    def test_terminal_states_are_terminal(self) -> None:
        for state in TERMINAL_STATES:
            assert LIFECYCLE_TRANSITIONS[state] == frozenset()


class TestModels:
    def test_location_country_is_upper_iso2(self) -> None:
        assert Location(raw="Pune", country="in").country == "IN"
        with pytest.raises(ValidationError):
            Location(raw="Pune", country="India")

    def test_salary_annualized(self) -> None:
        monthly = Salary(
            min_amount=100_000, max_amount=150_000, currency="INR", interval=SalaryInterval.MONTH
        )
        assert monthly.annualized() == (1_200_000, 1_800_000)

    def test_salary_validation(self) -> None:
        with pytest.raises(ValidationError):
            Salary(currency="USD")
        with pytest.raises(ValidationError):
            Salary(min_amount=10, max_amount=5, currency="USD")

    def test_posting_needs_a_source_and_forbids_unknown_fields(self) -> None:
        with pytest.raises(ValidationError):
            JobPosting(title="x", company="y", source_refs=[])
        with pytest.raises(ValidationError):
            _posting(unexpected="field")

    def test_screening_decision_consistency(self) -> None:
        ok = ScreeningDecision(eligible=True, outcome=S.SCREENED_ELIGIBLE)
        assert ok.eligible
        skipped = ScreeningDecision(
            eligible=False,
            outcome=S.SCREENED_SKIPPED,
            reasons=[ScreeningReason(code=ScreenCode.YEARS, detail="needs 8+ years")],
        )
        assert skipped.reasons[0].code is ScreenCode.YEARS
        with pytest.raises(ValidationError):
            ScreeningDecision(eligible=True, outcome=S.SCREENED_SKIPPED)
        with pytest.raises(ValidationError):
            ScreeningDecision(eligible=False, outcome=S.PREPARED)

    def test_opportunity_round_trips_through_json(self, sample_posting: JobPosting) -> None:
        opp = Opportunity(
            id="opp-1",
            member_id="asha",
            identity=sample_posting.identity(),
            posting=sample_posting,
            parked=ParkInfo(reason=ParkReason.CAPTCHA, detail="captcha on step 2"),
        )
        again = Opportunity.model_validate_json(opp.model_dump_json())
        assert again == opp
        assert again.is_parked

    def test_identifiers_are_validated(self, sample_posting: JobPosting) -> None:
        with pytest.raises(ValidationError):
            Opportunity(
                id="../../etc/passwd",
                member_id="asha",
                identity=sample_posting.identity(),
                posting=sample_posting,
            )


def test_store_protocol_is_runtime_checkable() -> None:
    class NotAStore:
        pass

    assert not isinstance(NotAStore(), OpportunityStore)
