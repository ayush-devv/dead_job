"""Ask once (ON8): every question parked jobs wait on is listed once; one answer is
saved and continues all of them."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from snoozehire.adapters.base import NEEDS_ANSWER_PREFIX
from snoozehire.contracts.jobs import LifecycleState, ParkInfo, ParkReason
from tests.console.conftest import Env, csrf_of, seed

QUESTION = "What is your notice period in days?"


def _asks(question: str) -> ParkInfo:
    return ParkInfo(
        reason=ParkReason.NEEDS_ANSWER, detail=f"{NEEDS_ANSWER_PREFIX}{question}", step="apply"
    )


def test_one_answer_continues_every_job_waiting_on_the_question(
    laptop: TestClient, env: Env
) -> None:
    first = seed(
        env.store,
        "asha",
        "SDE",
        "Acme Testbed",
        state=LifecycleState.PREPARED,
        parked=_asks(QUESTION),
    )
    second = seed(
        env.store,
        "asha",
        "SDE II",
        "Globex Testbed",
        state=LifecycleState.PREPARED,
        parked=_asks(QUESTION),
    )
    other = seed(
        env.store,
        "asha",
        "SRE",
        "Initech Testbed",
        state=LifecycleState.PREPARED,
        parked=_asks("Do you hold a security clearance?"),
    )
    page = laptop.get("/attention").text
    assert page.count(QUESTION) >= 1
    assert "Answer and continue 2 jobs" in page
    assert "Answer and continue 1 job" in page

    token = csrf_of(laptop, "/attention")
    response = laptop.post(
        "/attention/answer", data={"question": QUESTION, "answer": "30", "csrf_token": token}
    )
    assert response.status_code == 303
    resumed = {(r[1], r[3].get("answer")) for r in env.runner.resumed}
    assert resumed == {(first.id, "30"), (second.id, "30")}
    for opp in (first, second):
        stored = asyncio.run(env.store.get("asha", opp.id))
        assert stored is not None
        assert stored.parked is None
    still = asyncio.run(env.store.get("asha", other.id))
    assert still is not None
    assert still.parked is not None  # another question: still waiting
    assert "console.attention.answer_all" in env.actions()


def test_an_empty_answer_continues_nothing(laptop: TestClient, env: Env) -> None:
    seed(env.store, "asha", "SDE", "Acme Testbed", parked=_asks(QUESTION))
    token = csrf_of(laptop, "/attention")
    laptop.post("/attention/answer", data={"question": QUESTION, "answer": "", "csrf_token": token})
    assert env.runner.resumed == []
