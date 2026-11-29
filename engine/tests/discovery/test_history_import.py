"""Prior application history import (ON10) and its effect on screening (A8)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.jobs import LifecycleState, ScreenCode, can_transition
from snoozehire.discovery.history_import import (
    REASON,
    PriorApplication,
    import_prior_history,
    lifecycle_path,
    parse_history_csv,
    parse_history_text,
    parse_loose_date,
)
from snoozehire.screening import ApplicationHistory, Screener
from snoozehire.screening.history import PRIOR_APPLIED_AT
from tests.contracts.fakes import InMemoryOpportunityStore
from tests.discovery.helpers import FIXTURES, NOW, make_posting

HISTORY = FIXTURES / "history"
_S = LifecycleState


def test_parse_csv() -> None:
    result = parse_history_csv((HISTORY / "prior_applications.csv").read_text())
    assert [(r.company, r.title, r.applied_on, r.status) for r in result.records] == [
        ("Acme Careers Testbed", "Backend Engineer II", date(2026, 10, 1), _S.SUBMITTED),
        ("Globex Labs", "Python Developer", date(2026, 9, 15), _S.REJECTED),
        ("Initech Software", "Software Engineer", None, _S.INTERVIEW),
    ]
    assert result.records[0].url == "https://boards.greenhouse.io/acme/jobs/5550101"
    assert len(result.errors) == 3
    assert any("company" in e for e in result.errors)
    assert any("date" in e for e in result.errors)
    assert any("status" in e for e in result.errors)


def test_parse_csv_needs_columns() -> None:
    result = parse_history_csv("name,when\nAcme,2026-01-01\n")
    assert result.records == []
    assert "company column" in result.errors[0]


def test_parse_pasted_list() -> None:
    result = parse_history_text((HISTORY / "prior_list.txt").read_text())
    assert [(r.company, r.title, r.applied_on) for r in result.records] == [
        ("Acme Careers Testbed", "Backend Engineer II", date(2026, 10, 1)),
        ("Globex Labs", "Backend Engineer", None),
        ("Initech Software", "Software Engineer", date(2026, 9, 14)),
        ("Hooli Cloud", "Platform Engineer", None),
    ]
    assert len(result.errors) == 1


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-10-01", date(2026, 10, 1)),
        ("01/10/2026", date(2026, 10, 1)),
        ("1 Oct 2026", date(2026, 10, 1)),
        ("October 1, 2026", date(2026, 10, 1)),
        ("soon", None),
        ("", None),
    ],
)
def test_parse_loose_date(text: str, expected: date | None) -> None:
    assert parse_loose_date(text) == expected


@pytest.mark.parametrize(
    ("current", "target", "expected"),
    [
        (_S.DISCOVERED, _S.SUBMITTED, [_S.SCREENED_ELIGIBLE, _S.PREPARED, _S.SUBMITTED]),
        (
            _S.DISCOVERED,
            _S.REJECTED,
            [_S.SCREENED_ELIGIBLE, _S.PREPARED, _S.SUBMITTED, _S.REJECTED],
        ),
        (_S.SCREENED_SKIPPED, _S.SUBMITTED, [_S.SCREENED_ELIGIBLE, _S.PREPARED, _S.SUBMITTED]),
        (_S.SUBMITTED, _S.SUBMITTED, []),
        (_S.INTERVIEW, _S.SUBMITTED, []),
        (_S.SUBMITTED, _S.INTERVIEW, [_S.INTERVIEW]),
        (_S.REJECTED, _S.INTERVIEW, []),
    ],
)
def test_lifecycle_path(
    current: LifecycleState, target: LifecycleState, expected: list[LifecycleState]
) -> None:
    path = lifecycle_path(current, target)
    assert path == expected
    state = current
    for nxt in path:
        assert can_transition(state, nxt)
        state = nxt


async def test_import_walks_the_lifecycle_with_honest_reasons() -> None:
    store = InMemoryOpportunityStore()
    records = parse_history_csv((HISTORY / "prior_applications.csv").read_text()).records
    report = await import_prior_history(store, "asha", records, now=NOW)
    assert (report.created, report.merged, report.unchanged) == (3, 0, 0)
    opps = {o.posting.company: o for o in await store.list_for_member("asha")}
    acme = opps["Acme Careers Testbed"]
    assert acme.state is _S.SUBMITTED
    assert acme.posting.extras[PRIOR_APPLIED_AT] == "2026-10-01"
    assert opps["Globex Labs"].state is _S.REJECTED
    assert opps["Initech Software"].state is _S.INTERVIEW
    events = await store.history("asha", acme.id)
    assert [e.to_state for e in events] == [_S.SCREENED_ELIGIBLE, _S.PREPARED, _S.SUBMITTED]
    assert all(e.reason == REASON and e.actor == "member:asha" for e in events)


async def test_reimport_is_harmless() -> None:
    store = InMemoryOpportunityStore()
    records = [PriorApplication("Acme Careers Testbed", "Backend Engineer II", date(2026, 10, 1))]
    await import_prior_history(store, "asha", records, now=NOW)
    again = await import_prior_history(store, "asha", records, now=NOW)
    assert (again.created, again.merged, again.unchanged) == (0, 0, 1)
    (opp,) = await store.list_for_member("asha")
    assert len(await store.history("asha", opp.id)) == 3


async def test_imported_history_blocks_reapplying(
    asha_config: SnoozeHireConfig,
) -> None:
    """ON10 + A8: a job applied to before install is skipped, using the real date."""
    store = InMemoryOpportunityStore()
    recent = PriorApplication("Acme Careers Testbed", "Backend Engineer II", NOW.date())
    old = PriorApplication("Globex Labs", "Python Developer", (NOW - timedelta(days=200)).date())
    await import_prior_history(store, "asha", [recent, old], now=NOW)
    history = ApplicationHistory.from_opportunities(await store.list_for_member("asha"))
    screener = Screener(asha_config)
    same = screener.screen(make_posting(job_id="li-1"), history=history, now=NOW)
    assert {r.code for r in same.reasons} == {ScreenCode.ALREADY_APPLIED}
    other_req = make_posting(
        title="Python Developer", company="Globex Labs", job_id="new", requisition_id="G-2"
    )
    decision = screener.screen(other_req, history=history, now=NOW)
    # Applied 200 days ago per the import, so the 90-day cooldown has passed even
    # though the store stamped applied_at at import time.
    assert ScreenCode.COOLDOWN not in {r.code for r in decision.reasons}
