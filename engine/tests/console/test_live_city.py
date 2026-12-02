"""The living, interactive live view (``/live/state`` and the actions its cards use):
why each job waits and what it may do next, the AI turns each job used, when the next
runs are, today's mail by category (counts only), mail and new jobs that never make a
job "active", and JSON replies from the existing Needs attention and Run controls routes,
which still require the CSRF token."""

from __future__ import annotations

import asyncio
import dataclasses
import re
from datetime import UTC, datetime

from fastapi.testclient import TestClient

from snoozehire.console.app import create_app
from snoozehire.console.schedules import next_runs
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.config import ScheduleConfig, SnoozeHireConfig
from snoozehire.contracts.jobs import LifecycleState, ParkInfo, ParkReason
from snoozehire.contracts.policy import BudgetKind
from snoozehire.live import LiveBoard
from snoozehire.policy.service import BudgetStatus
from tests.console.conftest import Env, laptop_client, seed

_S = LifecycleState
_META = re.compile(r'<meta name="csrf-token" content="([^"]+)">')


class CountingBudgets:
    """Budget counters for one job; counts how often the console asked."""

    def __init__(self, opportunity_id: str) -> None:
        self.opportunity_id = opportunity_id
        self.calls = 0

    async def budget_status(self, member_id: str) -> list[BudgetStatus]:
        self.calls += 1
        assert member_id == "asha"
        return [
            BudgetStatus(
                BudgetKind.LLM_TURNS_PER_APPLICATION, "", self.opportunity_id, 94.0, 100.0
            ),
            BudgetStatus(BudgetKind.APPLICATIONS_PER_DAY, "2026-12-02", "", 3.0, 20.0),
        ]


class FixedMail:
    def __init__(self) -> None:
        self.since: list[datetime] = []

    async def counts_since(self, member_id: str, since: datetime) -> dict[str, int]:
        assert member_id == "asha"
        self.since.append(since)
        return {"interview": 1, "otp": 2}


def _client(env: Env, settings: ConsoleSettings, **deps: object) -> TestClient:
    return laptop_client(create_app(dataclasses.replace(env.deps, **deps), settings))


def test_each_job_says_why_it_waits_and_what_the_member_may_do(
    env: Env, laptop_settings: ConsoleSettings
) -> None:
    question = seed(
        env.store,
        "asha",
        "Data Engineer",
        "Northwind",
        state=_S.PREPARED,
        parked=ParkInfo(reason=ParkReason.NEEDS_ANSWER, detail="no saved answer for: Years of Go"),
    )
    budget = seed(
        env.store,
        "asha",
        "SDE II",
        "Initech",
        state=_S.PREPARED,
        parked=ParkInfo(reason=ParkReason.BUDGET_EXCEEDED, detail="llm_turns_per_application"),
    )
    site = seed(
        env.store,
        "asha",
        "Backend Engineer",
        "Globex Labs",
        state=_S.PREPARED,
        parked=ParkInfo(
            reason=ParkReason.SITE_NOT_ALLOWED,
            detail="the browser refused a navigation",
            host="globex.wd5.myworkdayjobs.com",
        ),
    )
    budgets = CountingBudgets(budget.id)
    mail = FixedMail()
    with _client(
        env, laptop_settings, live=LiveBoard(), budgets=budgets, mail_counts=mail
    ) as client:
        state = client.get("/live/state").json()
        client.get("/live/state")  # a second poll inside the cache window
    by_id = {b["id"]: b for b in state["buildings"]}
    assert by_id[question.id]["question"] == "Years of Go"
    assert by_id[question.id]["park"] == "needs_answer"
    assert by_id[budget.id]["fresh_budget"] is True
    assert by_id[budget.id]["turns"] == [94.0, 100.0]
    assert by_id[question.id]["turns"] is None
    assert by_id[site.id]["offer"] == "globex.wd5.myworkdayjobs.com"
    assert by_id[question.id]["offer"] == ""
    world = state["world"]
    assert world["killed"] is False
    assert world["paused"] is False
    assert world["models"] == {"apply": "sonnet", "strong": "opus"}
    assert set(world["next_runs"]) == {"apply", "discovery", "mail_monitor"}
    assert world["mail_today"] == {"interview": 1, "otp": 2}
    # Mail is counted from the member's own local midnight (Asia/Kolkata here).
    assert mail.since[0].utcoffset() is not None
    assert (mail.since[0].hour, mail.since[0].minute) == (0, 0)
    assert budgets.calls == 1  # the slower parts are reused between quick polls


def test_without_the_optional_ports_the_world_stays_small(
    env: Env, laptop_settings: ConsoleSettings
) -> None:
    seed(env.store, "asha", "SDE I", "Initech", state=_S.SUBMITTED)
    asyncio.run(env.policy.kill_switch.engage(member_id="asha", reason="test", actor="asha"))
    with _client(env, laptop_settings, live=LiveBoard()) as client:
        state = client.get("/live/state").json()
    assert state["world"]["killed"] is True
    assert state["world"]["mail_today"] is None
    assert state["buildings"][0]["turns"] is None


def test_mail_and_new_jobs_are_shown_but_never_make_a_job_active(
    env: Env, laptop_settings: ConsoleSettings
) -> None:
    job = seed(env.store, "asha", "Backend Engineer", "Globex Labs", state=_S.PREPARED)
    board = LiveBoard()
    board.publish("asha", job.id, "done", "job", "submitted")
    board.publish("asha", job.id, "mail", "interview", "new")
    board.publish("asha", job.id, "found", "job", "new")
    with _client(env, laptop_settings, live=board) as client:
        state = client.get("/live/state").json()
    assert state["active"] is None
    assert [e["label"] for e in state["events"]] == [
        "Applied!",
        "Mail: an interview invite!",
        "Found a new job",
    ]
    assert state["events"][1]["company"] == "Globex Labs"
    # A job in progress stays the active one when mail arrives meanwhile.
    board.publish("asha", job.id, "stage", "apply", "started")
    board.publish("asha", "", "mail", "rejection", "new")
    assert board.active("asha") == job.id


def test_the_cards_actions_answer_in_json_and_still_need_the_csrf_token(
    env: Env, laptop_settings: ConsoleSettings
) -> None:
    opp = seed(
        env.store,
        "asha",
        "Data Engineer",
        "Northwind",
        state=_S.PREPARED,
        parked=ParkInfo(reason=ParkReason.NEEDS_ANSWER, detail="no saved answer for: Prefix"),
    )
    with _client(env, laptop_settings, live=LiveBoard()) as client:
        page = client.get("/live").text
        found = _META.search(page)
        assert found is not None
        token = found.group(1)
        json = {"Accept": "application/json"}
        refused = client.post(
            f"/attention/{opp.id}/resolve", data={"action": "retry"}, headers=json
        )
        assert refused.status_code == 403
        done = client.post(
            f"/attention/{opp.id}/resolve",
            data={"action": "retry"},
            headers={**json, "X-CSRF-Token": token},
        )
        assert done.status_code == 200
        assert done.json() == {"ok": True, "message": "Trying Northwind: Data Engineer again."}
        nothing = client.post(
            f"/attention/{opp.id}/resolve",
            data={"action": "fresh_budget"},
            headers={**json, "X-CSRF-Token": token},
        )
        assert nothing.status_code == 409
        assert nothing.json()["ok"] is False
        run = client.post(
            "/controls/run-now", data={"module": "apply"}, headers={**json, "X-CSRF-Token": token}
        )
        assert run.status_code == 200
        assert run.json()["ok"] is True
        # The same routes still redirect for the console's own forms.
        form = client.post(
            "/controls/run-now",
            data={"module": "apply", "csrf_token": token},
            follow_redirects=False,
        )
        assert form.status_code == 303


def test_next_runs_follow_the_members_crons_in_their_zone() -> None:
    config = SnoozeHireConfig(
        member_id="asha",
        timezone="Asia/Kolkata",
        schedules=ScheduleConfig(
            apply="0 23 * * *", discovery="30 22 * * *", mail_monitor="*/45 * * * *"
        ),
    )
    runs = next_runs(config, datetime(2026, 12, 2, 12, 0, tzinfo=UTC))  # 17:30 in Kolkata
    assert runs == {
        "apply": "2026-12-02T23:00:00+05:30",
        "discovery": "2026-12-02T22:30:00+05:30",
        "mail_monitor": "2026-12-02T17:45:00+05:30",  # minutes 0 and 45
    }
