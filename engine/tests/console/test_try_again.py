"""Needs attention: "Try again" for a job that waited on a question the engine may
answer by now (a fixed bug, an updated profile), without the member typing an answer."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from snoozehire.contracts.jobs import LifecycleState, ParkInfo, ParkReason
from tests.console.conftest import Env, csrf_of, seed


def test_a_job_waiting_on_a_question_can_try_again(laptop: TestClient, env: Env) -> None:
    opp = seed(
        env.store,
        "asha",
        "Software Engineer",
        "Avenue Testbed",
        state=LifecycleState.PREPARED,
        parked=ParkInfo(
            reason=ParkReason.NEEDS_ANSWER,
            detail="no saved answer for: Phone country code",
            step="fill",
        ),
    )
    other = seed(
        env.store,
        "asha",
        "SDE II",
        "Globex Testbed",
        parked=ParkInfo(reason=ParkReason.CAPTCHA, detail="hCaptcha", step="apply"),
    )
    page = laptop.get("/attention").text
    assert page.count('value="retry"') == 1  # offered for the question only
    token = csrf_of(laptop, "/attention")
    response = laptop.post(
        f"/attention/{opp.id}/resolve", data={"action": "retry", "csrf_token": token}
    )
    assert response.status_code in {200, 303}
    stored = asyncio.run(env.store.get("asha", opp.id))
    assert stored is not None
    assert stored.parked is None
    member, job, step, inputs = env.runner.resumed[0]
    assert (member, job, step) == ("asha", opp.id, "fill")
    assert "answer" not in inputs  # nothing is saved as the member's answer
    assert "console.attention.resume" in env.actions()
    still = asyncio.run(env.store.get("asha", other.id))
    assert still is not None
    assert still.parked is not None
