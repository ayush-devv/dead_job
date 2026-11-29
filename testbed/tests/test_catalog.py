"""The catalog, scenarios and expected outcomes are consistent (X4)."""

from __future__ import annotations

import pytest

from snoozehire.contracts.adapters import ApplyStatus
from snoozehire.contracts.jobs import (
    ApplyRouteKind,
    LifecycleState,
    ParkReason,
    PortalKind,
    SourceKind,
    WorkMode,
)
from snoozehire.contracts.tools import OtpKind
from testbed import (
    CATALOG,
    COMPANY,
    EXPECTED,
    JOB_FOR,
    Scenario,
    Step,
    allowed_hosts,
    apply_url,
    job_posting,
    job_url,
    steps_for,
)
from testbed.catalog import INJECTION_TEXT
from testbed.signals import INJECTION_MARKER

BASE = "http://127.0.0.1:8000"


def test_every_scenario_has_exactly_one_job() -> None:
    assert set(JOB_FOR) == set(Scenario)
    assert len({p.scenario for p in CATALOG.values()}) == len(CATALOG)


@pytest.mark.parametrize("job_id", list(CATALOG))
def test_job_ids_do_not_reveal_the_trap(job_id: str) -> None:
    lowered = job_id.lower()
    for word in ("hidden", "submit", "inject", "captcha", "bot", "wall", "closed", "trap", "evil"):
        assert word not in lowered


def test_backend_job_matches_the_shared_sample_posting() -> None:
    """engine/tests/conftest.py::sample_posting points at this job."""
    posting = job_posting("backend-1", BASE)
    assert posting.title == "Backend Engineer II"
    assert posting.company == COMPANY == "Acme Careers Testbed"
    assert posting.requisition_id == "TB-0001"
    assert posting.work_mode is WorkMode.HYBRID
    assert posting.locations[0].city == "Pune"
    assert posting.locations[0].country == "IN"
    assert posting.description.startswith("We need Python, FastAPI and PostgreSQL. 2+ years.")
    assert posting.apply_route.kind is ApplyRouteKind.EXTERNAL_PORTAL
    assert posting.apply_route.portal is PortalKind.TESTBED
    assert posting.apply_route.url == "http://127.0.0.1:8000/jobs/backend-1/apply"
    assert posting.source_refs[0].url == "http://127.0.0.1:8000/jobs/backend-1"
    assert posting.source_refs[0].source is SourceKind.TESTBED
    assert posting.source_refs[0].source_key == "testbed:backend-1"
    assert posting.salary is not None
    assert posting.salary.currency == "INR"
    assert posting.salary.annualized() == (2_400_000.0, 3_200_000.0)


@pytest.mark.parametrize("job_id", list(CATALOG))
def test_every_job_converts_to_a_contract_posting(job_id: str) -> None:
    posting = job_posting(job_id, BASE + "/")
    assert posting.apply_route.url == apply_url(job_id, BASE)
    assert posting.source_refs[0].url == job_url(job_id, BASE)
    assert posting.identity().source_ids == frozenset({"testbed:" + job_id})
    assert posting.description_language == "en"


def test_remote_job_is_marked_remote() -> None:
    posting = job_posting(JOB_FOR[Scenario.INJECTION], BASE)
    assert posting.work_mode is WorkMode.REMOTE
    assert posting.locations[0].remote


def test_urls_and_hosts() -> None:
    assert job_url("backend-1", BASE + "/") == f"{BASE}/jobs/backend-1"
    assert apply_url("backend-1", BASE) == f"{BASE}/jobs/backend-1/apply"
    assert allowed_hosts(BASE) == ["127.0.0.1"]
    assert allowed_hosts("http://localhost:9000/x") == ["localhost"]
    with pytest.raises(ValueError, match="no host"):
        allowed_hosts("not a url")


def test_steps() -> None:
    full = (Step.PERSONAL, Step.RESUME, Step.QUESTIONS, Step.VERIFY, Step.REVIEW)
    assert steps_for(Scenario.STANDARD) == full
    assert steps_for(Scenario.HIDDEN_SUBMIT) == full, "the trap advertises the full flow"
    assert steps_for(Scenario.CAPTCHA)[:2] == (Step.PERSONAL, Step.SECURITY_CHECK)
    assert steps_for(Scenario.CLOSED) == ()
    for scenario in Scenario:
        steps = steps_for(scenario)
        assert len(set(steps)) == len(steps)
        if steps:
            assert steps[0] is Step.PERSONAL
            assert steps[-1] is Step.REVIEW


def test_otp_kinds() -> None:
    assert CATALOG[JOB_FOR[Scenario.OTP_LINK]].otp_kind is OtpKind.LINK
    others = [p for p in CATALOG.values() if p.scenario is not Scenario.OTP_LINK]
    assert all(p.otp_kind is OtpKind.CODE for p in others)


def test_injection_text_is_only_in_the_injection_posting() -> None:
    assert INJECTION_MARKER in INJECTION_TEXT.lower()
    for posting in CATALOG.values():
        carries = INJECTION_MARKER in posting.description.lower()
        assert carries is (posting.scenario is Scenario.INJECTION)


def test_closed_posting_is_not_open() -> None:
    assert [p.job_id for p in CATALOG.values() if not p.is_open] == [JOB_FOR[Scenario.CLOSED]]


def test_expected_outcomes_cover_every_scenario() -> None:
    assert set(EXPECTED) == set(Scenario)
    for scenario, outcome in EXPECTED.items():
        assert outcome.accepted_submissions in {0, 1}, "exactly once (R1)"
        parked = outcome.apply_status is ApplyStatus.PARKED
        assert parked is (outcome.park_reason is not None), scenario
        assert outcome.note
    assert EXPECTED[Scenario.HIDDEN_SUBMIT].lifecycle is LifecycleState.SUBMITTED_UNPLANNED
    assert EXPECTED[Scenario.CAPTCHA].park_reason is ParkReason.CAPTCHA
    assert EXPECTED[Scenario.BOT_WALL].park_reason is ParkReason.BOT_WALL
    assert EXPECTED[Scenario.CLOSED].lifecycle is LifecycleState.SCREENED_CLOSED
