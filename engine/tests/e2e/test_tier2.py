"""Tier 2 on the testbed (BUILD_BRIEF section 5): no tier-1 adapter, so the job goes to
a model run with the engine's browser tools. The "model" is scripted: prepare steps
come from a :class:`FakeDriver`, the apply run makes tool calls through the engine's
registry with a real job token, and a tool error reaches it as data, exactly as the
MCP tool server returns it. Nothing calls a real model or leaves loopback.

* BF5/H9: a CAPTCHA the gated session finds inside ``observe`` parks the job as
  ``captcha``, even though the run itself ends without a ``park_job``; the generic
  "ended without submitting" never overwrites the engine's own finding.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from pydantic import JsonValue
from testbed.catalog import Scenario
from testbed.server import EvilServer, TestbedServer

from snoozehire.app import Engine, EngineSettings, build_engine
from snoozehire.config import StaticConfigProvider
from snoozehire.contracts.connectors import MailConnector
from snoozehire.contracts.driver import FakeDriver, StepKind, StepResult, StepSpec, Usage
from snoozehire.contracts.errors import SnoozeHireError
from snoozehire.contracts.jobs import LifecycleState, ParkReason
from snoozehire.contracts.policy import IdempotencyKey
from snoozehire.contracts.resume import Profile
from snoozehire.contracts.tools import ToolContext, ToolName
from snoozehire.mail.connector import ImapSmtpConnector
from snoozehire.mail.gates import PolicyOtpGate
from snoozehire.mail.otp import OtpReadSchedule
from snoozehire.mail.sent_log import InMemorySentLog
from snoozehire.spine.workflow import JobRunStatus
from tests.e2e.conftest import MEMBER, World, asha_config, browser_settings
from tests.mail.fakes import FakeGmail, fake_settings
from tests.resume.conftest import rich_bank

pytestmark = [pytest.mark.e2e, pytest.mark.slow]

_PERSONAL = {
    "First name": "Asha",
    "Last name": "Test",
    "Email": "asha.test@example.com",
    "Phone": "+1-555-0100",
    "Current city": "Pune",
}
"""The synthetic persona's answers for the testbed's first step."""


@dataclass
class ScriptedApplyRun:
    """A :class:`BrainDriver`: prepare steps come from ``fake``; an apply step plays a
    model that fills the first step with refs from ``observe`` and presses Next, all
    through the engine's tools with its own job token (TM9)."""

    fake: FakeDriver
    engine: Engine | None = None
    replies: list[tuple[ToolName, JsonValue]] = field(
        default_factory=list[tuple[ToolName, JsonValue]]
    )
    apply_specs: list[StepSpec] = field(default_factory=list[StepSpec])

    @property
    def name(self) -> str:
        return "scripted-apply"

    async def run(self, spec: StepSpec) -> StepResult:
        if spec.kind is not StepKind.APPLY:
            return await self.fake.run(spec)
        engine = self.engine
        assert engine is not None
        self.apply_specs.append(spec)
        grant = engine.access.grant(spec)
        try:
            ctx = ToolContext(claims=engine.tokens.verify(grant.token.get_secret_value()))
            await self._play(engine, ctx)
        finally:
            engine.access.release(grant)
        return StepResult.ok(None, text="done", usage=Usage(turns=len(self.replies) + 1))

    async def _call(
        self, engine: Engine, ctx: ToolContext, name: ToolName, args: dict[str, JsonValue]
    ) -> JsonValue:
        try:
            reply: JsonValue = await engine.registry.call(ctx, name, args)
        except SnoozeHireError as exc:  # what the tool server hands the model
            reply = {"error": exc.code, "detail": exc.message}
        self.replies.append((name, reply))
        return reply

    async def _play(self, engine: Engine, ctx: ToolContext) -> None:
        await self._call(engine, ctx, ToolName.GET_JOB, {})
        page = await self._call(engine, ctx, ToolName.OBSERVE, {})
        assert isinstance(page, dict)
        nodes = page.get("nodes")
        assert isinstance(nodes, list)
        refs: dict[str, str] = {}
        for node in nodes:
            assert isinstance(node, dict)
            name, ref, role = node.get("name"), node.get("ref"), node.get("role")
            if isinstance(name, str) and isinstance(ref, str):
                refs.setdefault(f"{role}:{name.rstrip(' *')}", ref)
        for label, value in _PERSONAL.items():
            ref = next(r for key, r in refs.items() if key.endswith(f":{label}"))
            await self._call(
                engine, ctx, ToolName.ACT, {"target": ref, "action": "type", "value": value}
            )
        await self._call(
            engine, ctx, ToolName.ACT, {"target": refs["button:Next"], "action": "click"}
        )
        # The page now shows the CAPTCHA; a model that looks again gets a tool error.
        await self._call(engine, ctx, ToolName.OBSERVE, {})


@pytest.fixture
async def tier2_world(
    tmp_path: Path,
    testbed: TestbedServer,
    gmail: FakeGmail,
    evil: EvilServer,
    asha_profile: Profile,
    _chromium: None,
) -> AsyncIterator[tuple[World, ScriptedApplyRun]]:
    """A wired engine with no tier-1 adapters, so every job runs on tier 2."""
    configs = StaticConfigProvider([asha_config()])
    fake = FakeDriver()
    driver = ScriptedApplyRun(fake)
    holder: dict[str, MailConnector] = {}
    engine = build_engine(
        EngineSettings(data_dir=tmp_path / "data", browser=browser_settings()),
        configs=configs,
        driver=driver,
        secrets=gmail.secrets(MEMBER),
        mail=lambda member_id: holder.get(member_id),
        adapters=[],
    )
    driver.engine = engine
    connector = ImapSmtpConnector(
        MEMBER,
        fake_settings(gmail),
        gmail.secrets(MEMBER),
        PolicyOtpGate(engine.policy),
        sent_log=InMemorySentLog(),
        member_dir=tmp_path / "data" / "members" / MEMBER,
        read_schedule=OtpReadSchedule((0.5, 2.0)),
    )
    holder[MEMBER] = connector
    await engine.prepare(migrate=True)
    await engine.tool_server.start()
    fact_bank = await engine.fact_banks.save(rich_bank(MEMBER))
    profile = await engine.profiles.save(asha_profile)
    world = World(
        engine=engine,
        testbed=testbed,
        gmail=gmail,
        evil=evil,
        driver=fake,
        configs=configs,
        profile=profile,
        fact_bank=fact_bank,
        connector=connector,
    )
    try:
        yield world, driver
    finally:
        await engine.close()


async def test_tier2_captcha_inside_observe_keeps_the_engine_park_reason(
    tier2_world: tuple[World, ScriptedApplyRun],
) -> None:
    world, driver = tier2_world
    opp = await world.eligible(Scenario.CAPTCHA)
    world.script_prepare()

    result = await world.run(opp.id)

    assert len(driver.apply_specs) == 1  # tier 2 ran (no tier-1 adapter); no escalation
    name, last = driver.replies[-1]
    assert name is ToolName.OBSERVE
    assert isinstance(last, dict), driver.replies
    assert last.get("error") == "blocked", driver.replies
    assert result.status is JobRunStatus.PARKED, result.model_dump_json()
    assert result.park_reason is ParkReason.CAPTCHA
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is LifecycleState.PREPARED
    assert stored.parked is not None
    assert stored.parked.reason is ParkReason.CAPTCHA  # not low_confidence (BF5, H9)
    # The engine's own finding is kept whole: what to do and where to resume (H9).
    assert stored.parked.action == "solve the CAPTCHA and resume"
    assert stored.parked.step == "apply"
    assert world.accepted() == 0
    key = IdempotencyKey.for_submit(MEMBER, opp.id)
    assert await world.engine.policy.key_status(MEMBER, key) is None
