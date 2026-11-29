"""The long-running engine (ADR-0001, ADR-0011, H1, H3, H7): ``console serve`` starts the
tool server, the DBOS spine on the engine's database and every member's schedules, and
jobs queued on it run through exactly the same wiring as inline runs."""

from __future__ import annotations

import pytest
from dbos import DBOS
from testbed.catalog import Scenario

from snoozehire.app.runtime import EngineRuntime
from snoozehire.spine.runtime import ScheduledModule
from snoozehire.spine.workflow import JobRunStatus
from tests.e2e.conftest import MEMBER, World

pytestmark = [pytest.mark.e2e, pytest.mark.slow]


async def _members() -> list[str]:
    return [MEMBER]


async def test_durable_spine_applies_once_and_halts(world: World) -> None:
    opp = await world.eligible(Scenario.STANDARD)
    world.script_prepare()
    runtime = EngineRuntime(
        world.engine,
        members=_members,
        polling_interval_s=0.05,
        extra_config={"scheduler_polling_interval_sec": 0.2},
    )
    await runtime.start()
    try:
        # The tool server tier-2 runs connect to is up (loopback, per-job tokens).
        assert world.engine.access.url.startswith("http://127.0.0.1:")
        names = {s["schedule_name"] for s in await DBOS.list_schedules_async()}
        assert {f"{MEMBER}:{m.value}" for m in ScheduledModule} <= names

        report = await runtime.spine.wait(await runtime.submit(MEMBER, opp.id))
        assert report.status is JobRunStatus.SUBMITTED, report.model_dump_json()
        assert world.accepted() == 1

        again = await runtime.spine.wait(await runtime.submit(MEMBER, opp.id))
        assert again.status is JobRunStatus.SKIPPED
        assert world.accepted() == 1

        await runtime.halt(MEMBER, "member pressed stop")
        assert await world.engine.policy.kill_switch.is_engaged(MEMBER)
    finally:
        await runtime.stop_kill_switch_watch()
        await runtime.stop_maintenance()
        await runtime.spine.stop()  # the world fixture closes the engine
