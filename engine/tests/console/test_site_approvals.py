"""Approve once: "Allow <domain> for <employer> and continue" in Needs attention, and the
list of allowed sites on the Settings page (ADR-0005, spine/approvals.py)."""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path

from fastapi.testclient import TestClient

from snoozehire.console.app import create_app
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.jobs import LifecycleState, ParkInfo, ParkReason
from snoozehire.spine.approvals import FileSiteApprovals
from tests.console.conftest import Env, csrf_of, laptop_client, seed

IDP = "atozpublic.api.cupid-na.idprism-auth.example.dev"
APPLY = "https://www.example.jobs/en/jobs/10580008/software-development-engineer-i"


def _refused(host: str | None = IDP) -> ParkInfo:
    return ParkInfo(
        reason=ParkReason.SITE_NOT_ALLOWED,
        detail=f"the apply flow went to {host}, a site this job may not open",
        action="allow the site for this employer if it is theirs, or apply by hand",
        step="apply",
        host=host,
    )


def _client(
    env: Env, settings: ConsoleSettings, tmp_path: Path
) -> tuple[TestClient, FileSiteApprovals]:
    approvals = FileSiteApprovals(tmp_path)
    deps = dataclasses.replace(env.deps, site_approvals=approvals)
    return laptop_client(create_app(deps, settings)), approvals


def test_allowing_the_site_saves_it_for_the_employer_and_continues(
    env: Env, laptop_settings: ConsoleSettings, tmp_path: Path
) -> None:
    client, approvals = _client(env, laptop_settings, tmp_path)
    opp = seed(
        env.store,
        "asha",
        "SDE I",
        "Example Jobs Co",
        state=LifecycleState.PREPARED,
        url=APPLY,
        parked=_refused(),
    )
    page = client.get("/attention").text
    assert "Allow example.dev for example.jobs and continue" in page
    token = csrf_of(client, "/attention")
    response = client.post(
        f"/attention/{opp.id}/resolve", data={"action": "allow_site", "csrf_token": token}
    )
    assert response.status_code == 303
    assert asyncio.run(approvals.for_site("asha", "example.jobs")) == ["example.dev"]
    stored = asyncio.run(env.store.get("asha", opp.id))
    assert stored is not None
    assert stored.parked is None
    assert env.runner.resumed[0][:3] == ("asha", opp.id, "apply")
    assert "console.attention.allow_site" in env.actions()

    settings = client.get("/settings").text
    assert "example.dev" in settings
    assert "example.jobs" in settings
    token = csrf_of(client, "/settings")
    client.post(
        "/settings/site-approvals/remove",
        data={"site": "example.jobs", "domain": "example.dev", "csrf_token": token},
    )
    assert asyncio.run(approvals.for_site("asha", "example.jobs")) == []
    assert "console.site_approval.remove" in env.actions()


def test_only_an_engine_observed_allowable_site_can_be_allowed(
    env: Env, laptop_settings: ConsoleSettings, tmp_path: Path
) -> None:
    client, approvals = _client(env, laptop_settings, tmp_path)
    other = seed(
        env.store,
        "asha",
        "SDE",
        "Acme Testbed",
        url=APPLY,
        parked=ParkInfo(reason=ParkReason.SIGN_IN_REQUIRED, detail="go to evil.example"),
    )
    linkedin = seed(
        env.store,
        "asha",
        "SDE II",
        "Globex Testbed",
        url=APPLY,
        parked=_refused("www.linkedin.com"),
    )
    page = client.get("/attention").text
    assert "and continue" not in page
    token = csrf_of(client, "/attention")
    for opp in (other, linkedin):
        client.post(
            f"/attention/{opp.id}/resolve", data={"action": "allow_site", "csrf_token": token}
        )
        stored = asyncio.run(env.store.get("asha", opp.id))
        assert stored is not None
        assert stored.parked is not None  # still parked: nothing to allow
    assert asyncio.run(approvals.all("asha")) == {}
    assert env.runner.resumed == []
