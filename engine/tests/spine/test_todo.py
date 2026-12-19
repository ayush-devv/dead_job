"""The daily 5-minute to-do (spine/todo.py): human-only parks batched into one
notification a morning, nothing when the list is empty, sent outside the run window."""

from __future__ import annotations

from datetime import UTC, datetime, time
from pathlib import Path

from snoozehire.contracts.config import RunWindow, ScheduleConfig, SnoozeHireConfig
from snoozehire.contracts.connectors import (
    Notification,
    NotificationKind,
    NotifyResult,
    Priority,
)
from snoozehire.contracts.jobs import LifecycleState, ParkInfo, ParkReason
from snoozehire.contracts.resume import FactBank, Profile
from snoozehire.spine.runtime import MODULE_FOR, ScheduledModule, Ticker
from snoozehire.spine.todo import DailyTodo, build_todo, sign_in_command, todo_text
from tests.console.conftest import seed_async
from tests.contracts.fakes import InMemoryOpportunityStore
from tests.spine.harness import Harness
from tests.spine.test_run_budget_and_ticks import RecordingSubmit

AT = datetime(2026, 12, 4, 2, 30, tzinfo=UTC)


class RecordingNotifier:
    name = "recording"

    def __init__(self) -> None:
        self.sent: list[Notification] = []

    async def notify(self, notification: Notification) -> NotifyResult:
        self.sent.append(notification)
        return NotifyResult(channel=self.name, delivered=True)


async def _seed_all(store: InMemoryOpportunityStore) -> None:
    prepared = LifecycleState.PREPARED
    await seed_async(
        store,
        "asha",
        "SDE I",
        "Globex",
        state=prepared,
        url="https://careers.globex.example/jobs/1",
        parked=ParkInfo(reason=ParkReason.CAPTCHA, detail="a CAPTCHA"),
    )
    # LinkedIn's checks pause the member's own account (S7): only those reach the to-do.
    await seed_async(
        store,
        "asha",
        "SDE IV",
        "Wayne",
        state=prepared,
        url="https://www.linkedin.com/jobs/view/42/",
        parked=ParkInfo(reason=ParkReason.CAPTCHA, detail="a CAPTCHA"),
    )
    for title in ("SDE II", "SDE III"):
        await seed_async(
            store,
            "asha",
            title,
            "Initech",
            state=prepared,
            url=f"https://initech.wd5.myworkdayjobs.example/job/{title[-1]}",
            parked=ParkInfo(reason=ParkReason.SIGN_IN_REQUIRED, detail="sign in"),
        )
    await seed_async(store, "asha", "Backend", "Hooli", state=LifecycleState.UNKNOWN)
    await seed_async(
        store,
        "asha",
        "Platform",
        "Umbrella",
        state=prepared,
        url="https://jobs.umbrella.example/1",
        parked=ParkInfo(
            reason=ParkReason.SITE_NOT_ALLOWED,
            detail="left the pinned hosts",
            host="sso.idp.example",
        ),
    )
    # Not human-only: the engine can retry these itself, so they stay off the to-do.
    await seed_async(
        store,
        "asha",
        "Data",
        "Stark",
        state=prepared,
        parked=ParkInfo(reason=ParkReason.STUCK, detail="loop"),
    )


async def test_the_todo_groups_only_human_work() -> None:
    store = InMemoryOpportunityStore()
    await _seed_all(store)
    todo = await DailyTodo(store, None).build("asha")
    # A careers site's CAPTCHA is retried or skipped by the engine: never on the to-do.
    assert [i.jobs for i in todo.walls] == [["Wayne: SDE IV"]]
    assert todo.walls[0].link == "https://www.linkedin.com/jobs/view/42/"
    assert len(todo.sign_ins) == 1  # one line per site, both jobs on it
    sign_in = todo.sign_ins[0]
    assert sign_in.site == "initech.wd5.myworkdayjobs.example"
    assert sorted(sign_in.jobs) == ["Initech: SDE II", "Initech: SDE III"]
    assert sign_in.command == (
        "snoozehire vault account add initech.wd5.myworkdayjobs.example "
        "--email <your sign-in email> --member asha"
    )
    assert [i.jobs for i in todo.unconfirmed] == [["Hooli: Backend"]]
    assert [(i.site, i.jobs) for i in todo.approvals] == [
        ("sso.idp.example", ["Umbrella: Platform"])
    ]
    assert todo.count == 4
    text = todo_text(todo)
    assert "Stark" not in text
    assert "Globex" not in text
    assert "https://www.linkedin.com/jobs/view/42/" in text
    assert "snoozehire vault account add initech.wd5.myworkdayjobs.example" in text


def test_the_command_names_a_member_other_than_local() -> None:
    assert sign_in_command("local", "acme.example").endswith("<your sign-in email>")
    assert sign_in_command("bo", "acme.example").endswith(" --member bo")


async def test_a_non_web_apply_link_is_never_offered() -> None:
    assert build_todo("asha", []).empty
    store = InMemoryOpportunityStore()
    opp = await seed_async(
        store,
        "asha",
        "SDE I",
        "Globex",
        state=LifecycleState.PREPARED,
        url="javascript:alert(1)",
        parked=ParkInfo(reason=ParkReason.BOT_WALL),
    )
    todo = build_todo("asha", [opp])
    assert len(todo.walls) == 1
    assert todo.walls[0].link is None


async def test_one_notification_a_day_and_none_when_empty() -> None:
    store = InMemoryOpportunityStore()
    notifier = RecordingNotifier()
    daily = DailyTodo(store, notifier)
    assert await daily.tick("asha", AT) is None  # nothing to do: nothing sent
    assert notifier.sent == []

    await _seed_all(store)
    report = await daily.tick("asha", AT)
    assert report is not None
    assert len(notifier.sent) == 1
    sent = notifier.sent[0]
    assert sent.kind is NotificationKind.ACTION_NEEDED
    assert sent.priority is Priority.HIGH
    assert sent.dedupe_key == "human-todo:asha:2026-12-04"
    assert "4 thing(s)" in sent.title
    assert len(sent.body) <= 4000


def test_the_schedule_is_a_morning_cron() -> None:
    assert ScheduleConfig().human_todo == "0 8 * * *"
    assert ScheduledModule.HUMAN_TODO.value in ScheduleConfig.model_fields


async def test_the_todo_tick_runs_outside_the_run_window(
    tmp_path: Path, asha_config: SnoozeHireConfig, asha_fact_bank: FactBank, asha_profile: Profile
) -> None:
    h = Harness(tmp_path, asha_config, asha_fact_bank, asha_profile)
    ran: list[str] = []

    async def todo(member_id: str, scheduled_at: datetime) -> dict[str, int]:
        ran.append(member_id)
        return {"walls": 1}

    ticker = Ticker(h.services(), RecordingSubmit(), {ScheduledModule.HUMAN_TODO: todo})
    h.config.run_window = RunWindow(start=time(1, 0), end=time(5, 0), timezone="Asia/Kolkata")
    report = await ticker.tick("asha", ScheduledModule.HUMAN_TODO, AT)
    assert report.status == "ran"
    assert ran == ["asha"]
    assert MODULE_FOR[ScheduledModule.HUMAN_TODO].value == "monitor"


async def test_a_two_factor_stop_gets_no_account_command() -> None:
    store = InMemoryOpportunityStore()
    opp = await seed_async(
        store,
        "asha",
        "SDE I",
        "Globex",
        state=LifecycleState.PREPARED,
        url="https://careers.globex.example/jobs/1",
        parked=ParkInfo(reason=ParkReason.TWO_FACTOR, detail="a code"),
    )
    todo = build_todo("asha", [opp])
    assert todo.sign_ins[0].command is None
    assert "vault account add" not in todo_text(todo)
