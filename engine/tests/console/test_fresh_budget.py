"""Needs attention: "Try again with a fresh AI budget" for a job that ran out (T7)."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from snoozehire.contracts.jobs import LifecycleState, ParkInfo, ParkReason
from tests.console.conftest import Env, csrf_of, seed


def _parked(reason: ParkReason, detail: str) -> ParkInfo:
    return ParkInfo(reason=reason, detail=detail, step="prepare")


def test_a_job_out_of_budget_can_try_again(laptop: TestClient, env: Env) -> None:
    opp = seed(
        env.store,
        "asha",
        "SDE",
        "Acme Testbed",
        state=LifecycleState.PREPARED,
        parked=_parked(ParkReason.BUDGET_EXCEEDED, "used 41 of 40"),
    )
    other = seed(
        env.store,
        "asha",
        "SDE II",
        "Globex Testbed",
        parked=_parked(ParkReason.CAPTCHA, "hCaptcha"),
    )
    page = laptop.get("/attention").text
    assert page.count("Try again with a fresh AI budget") == 1
    token = csrf_of(laptop, "/attention")
    laptop.post(
        f"/attention/{opp.id}/resolve", data={"action": "fresh_budget", "csrf_token": token}
    )
    assert env.policy.budget_resets == [("asha", opp.id, "member:asha")]
    stored = asyncio.run(env.store.get("asha", opp.id))
    assert stored is not None
    assert stored.parked is None
    assert env.runner.resumed[0][:3] == ("asha", opp.id, "prepare")
    assert "console.attention.fresh_budget" in env.actions()
    # Not offered (and refused) for a job that stopped for another reason.
    laptop.post(
        f"/attention/{other.id}/resolve", data={"action": "fresh_budget", "csrf_token": token}
    )
    assert len(env.policy.budget_resets) == 1
