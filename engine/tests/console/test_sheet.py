"""The monitoring sheet: row mapping, filters, funnel, escaping and member scoping (E7, TM2)."""

from __future__ import annotations

from datetime import date

from fastapi import FastAPI
from fastapi.testclient import TestClient

from snoozehire.console.sheet import (
    FUNNEL_LABELS,
    SheetFilter,
    counts_by_state,
    funnel,
    matches,
    member_opportunities,
    parked_by_reason,
    resume_version,
    row_for,
    sheet_rows,
)
from snoozehire.contracts.jobs import LifecycleState, ParkInfo, ParkReason, SourceKind
from tests.console.conftest import ASHA, BO, Env, seed, seed_async, server_client
from tests.contracts.fakes import InMemoryOpportunityStore

_S = LifecycleState


async def test_row_for_maps_every_column(env: Env) -> None:
    opp = await seed_async(
        env.store,
        "asha",
        "Backend Engineer",
        "Acme Testbed",
        state=_S.SUBMITTED,
        ats_score=91.5,
    )
    opp = opp.model_copy(update={"resume_sha256": "a" * 64, "next_action": "wait for reply"})
    row = row_for(opp)
    assert row.opportunity_id == opp.id
    assert row.status is _S.SUBMITTED
    assert row.company == "Acme Testbed"
    assert row.role == "Backend Engineer"
    assert row.location == "Pune, India"
    assert row.source == "jobspy"
    assert row.resume_version == "sha256:aaaaaaaaaaaa"
    assert row.ats_score == 91.5
    assert row.applied_at is not None
    assert row.next_action == "wait for reply"
    assert row.url == "https://careers.example.com/jobs/1"


async def test_row_for_parked_uses_park_action(env: Env) -> None:
    park = ParkInfo(reason=ParkReason.CAPTCHA, detail="captcha on step 2", action="solve it")
    opp = await seed_async(env.store, "asha", "SDE", "Acme Testbed", parked=park)
    row = row_for(opp)
    assert row.parked_reason is ParkReason.CAPTCHA
    assert row.next_action == "solve it"


def test_resume_version_falls_back_to_fact_bank(env: Env) -> None:
    opp = seed(env.store, "asha", "SDE", "Acme Testbed")
    assert resume_version(opp) == ""
    assert resume_version(opp.model_copy(update={"fact_bank_version": 3})) == "facts-v3"


def test_filter_from_query_is_lenient() -> None:
    flt = SheetFilter.from_query(
        {
            "state": "submitted",
            "parked": "yes",
            "source": "jobspy",
            "q": "  acme ",
            "since": "2026-11-01",
            "until": "not-a-date",
        }
    )
    assert flt.state is _S.SUBMITTED
    assert flt.parked is True
    assert flt.source is SourceKind.JOBSPY
    assert flt.q == "acme"
    assert flt.since == date(2026, 11, 1)
    assert flt.until is None
    junk = SheetFilter.from_query({"state": "bogus", "parked": "maybe", "source": "x"})
    assert junk == SheetFilter()


def test_filter_round_trips_through_query() -> None:
    flt = SheetFilter(state=_S.INTERVIEW, parked=False, q="pune", since=date(2026, 1, 2))
    parsed = SheetFilter.from_query(dict(pair.split("=") for pair in flt.to_query().split("&")))
    assert parsed == flt


def test_matches_each_filter(env: Env) -> None:
    opp = seed(env.store, "asha", "Backend Engineer", "Acme Testbed", city="Hyderabad")
    assert matches(opp, SheetFilter())
    assert matches(opp, SheetFilter(q="hyderabad"))
    assert matches(opp, SheetFilter(q="ACME"))
    assert not matches(opp, SheetFilter(q="frontend"))
    assert not matches(opp, SheetFilter(state=_S.SUBMITTED))
    assert matches(opp, SheetFilter(parked=False))
    assert not matches(opp, SheetFilter(parked=True))
    assert matches(opp, SheetFilter(source=SourceKind.JOBSPY))
    assert not matches(opp, SheetFilter(source=SourceKind.LINKEDIN_SEARCH))
    today = opp.created_at.date()
    assert matches(opp, SheetFilter(since=today, until=today))
    assert not matches(opp, SheetFilter(since=date(today.year + 1, 1, 1)))
    assert not matches(opp, SheetFilter(until=date(today.year - 1, 1, 1)))


async def test_member_opportunities_pages_through_the_store() -> None:
    store = InMemoryOpportunityStore()
    for i in range(1203):
        await seed_async(store, "asha", f"Role {i}", "Acme Testbed")
    await seed_async(store, "bo", "Role", "Other Testbed")
    rows = await member_opportunities(store, "asha")
    assert len(rows) == 1203
    assert {o.member_id for o in rows} == {"asha"}
    assert len(await member_opportunities(store, "asha", max_rows=600)) == 600


async def test_funnel_counts_reached_stages(env: Env) -> None:
    for title, state in [
        ("A", _S.DISCOVERED),
        ("B", _S.SCREENED_SKIPPED),
        ("C", _S.SCREENED_ELIGIBLE),
        ("D", _S.SUBMITTED),
        ("E", _S.INTERVIEW),
        ("F", _S.OFFER),
        ("G", _S.REJECTED),
    ]:
        await seed_async(env.store, "asha", title, "Acme Testbed", state=state)
    opps = await member_opportunities(env.store, "asha")
    stages = {s.label: s.count for s in funnel(opps)}
    assert list(stages) == list(FUNNEL_LABELS)
    assert stages["Discovered"] == 7
    assert stages["Eligible"] == 5
    assert stages["Submitted"] == 4  # D, E, F and the rejected one that was applied to
    assert stages["Interview"] == 2
    assert stages["Offer"] == 1
    assert funnel([])[0].percent == 0
    by_state = counts_by_state(opps)
    assert by_state[_S.OFFER] == 1
    assert _S.PREPARED not in by_state


async def test_parked_by_reason(env: Env) -> None:
    for i, reason in enumerate([ParkReason.CAPTCHA, ParkReason.CAPTCHA, ParkReason.NEEDS_ANSWER]):
        await seed_async(
            env.store, "asha", f"R{i}", "Acme Testbed", parked=ParkInfo(reason=reason)
        )
    opps = await member_opportunities(env.store, "asha")
    assert parked_by_reason(opps) == {ParkReason.CAPTCHA: 2, ParkReason.NEEDS_ANSWER: 1}


async def test_sheet_rows_applies_filter(env: Env) -> None:
    await seed_async(env.store, "asha", "Backend", "Acme Testbed", state=_S.SUBMITTED)
    await seed_async(env.store, "asha", "Frontend", "Beta Testbed")
    rows = await sheet_rows(env.store, "asha", SheetFilter(state=_S.SUBMITTED))
    assert [r.role for r in rows] == ["Backend"]


# --------------------------------------------------------------------------- page


def test_sheet_page_shows_rows_funnel_and_filters(server_app: FastAPI, env: Env) -> None:
    seed(env.store, "asha", "Backend Engineer", "Acme Testbed", state=_S.INTERVIEW)
    seed(env.store, "asha", "Data Engineer", "Beta Testbed")
    client = server_client(server_app, ASHA.tailscale_login)
    page = client.get("/sheet").text
    assert "Backend Engineer" in page and "Data Engineer" in page
    assert "<progress" in page and "Interview" in page
    filtered = client.get("/sheet?state=interview").text
    assert "Backend Engineer" in filtered
    assert "Data Engineer" not in filtered
    assert 'href="/sheet/export.csv?state=interview"' in filtered


def test_sheet_htmx_returns_rows_partial(server_app: FastAPI, env: Env) -> None:
    seed(env.store, "asha", "Backend Engineer", "Acme Testbed")
    client = server_client(server_app, ASHA.tailscale_login)
    response = client.get("/sheet?q=backend", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "<html" not in response.text
    assert "Backend Engineer" in response.text


def test_sheet_escapes_untrusted_posting_text(server_app: FastAPI, env: Env) -> None:
    seed(
        env.store,
        "asha",
        "<script>alert(1)</script>",
        'Evil" onmouseover="x',
        url="javascript:alert(1)",
    )
    client = server_client(server_app, ASHA.tailscale_login)
    page = client.get("/sheet").text
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert 'onmouseover="x' not in page
    assert 'href="javascript:' not in page


def test_member_sees_only_their_own_rows(server_app: FastAPI, env: Env) -> None:
    seed(env.store, "asha", "Asha Role", "Acme Testbed")
    seed(env.store, "bo", "Bo Secret Role", "Hidden Testbed")
    asha = server_client(server_app, ASHA.tailscale_login)
    page = asha.get("/sheet").text
    assert "Asha Role" in page
    assert "Bo Secret Role" not in page
    export = asha.get("/sheet/export.json").text
    assert "Bo Secret Role" not in export
    bo = server_client(server_app, BO.tailscale_login)
    assert "Asha Role" not in bo.get("/sheet").text


def test_root_redirects_to_sheet(server_app: FastAPI) -> None:
    client = server_client(server_app, ASHA.tailscale_login)
    response = client.get("/")
    assert response.status_code == 303
    assert response.headers["location"] == "/sheet"


def test_unknown_export_format_is_404(laptop: TestClient) -> None:
    assert laptop.get("/sheet/export.exe").status_code == 404
