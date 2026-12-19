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

from collections.abc import AsyncIterator, Awaitable, Callable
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
from snoozehire.contracts.jobs import LifecycleState, ParkReason, ScreeningDecision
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


class ModelTools:
    """What a scripted "model" can do in one apply run: engine tool calls with its own
    job token (TM9), tool errors coming back as data, as the MCP tool server returns
    them. It only ever sees ``observe`` refs and tool outputs."""

    def __init__(self, run: ScriptedApplyRun, engine: Engine, ctx: ToolContext) -> None:
        self._run = run
        self._engine = engine
        self._ctx = ctx
        self.refs: dict[str, str] = {}
        self.options: dict[str, list[str]] = {}

    async def call(self, name: ToolName, args: dict[str, JsonValue] | None = None) -> JsonValue:
        try:
            reply: JsonValue = await self._engine.registry.call(self._ctx, name, args or {})
        except SnoozeHireError as exc:  # what the tool server hands the model
            reply = {"error": exc.code, "detail": exc.message}
        self._run.replies.append((name, reply))
        return reply

    async def observe(self) -> dict[str, str]:
        """``role:label`` -> ref for every node of the page (labels without " *")."""
        page = await self.call(ToolName.OBSERVE)
        assert isinstance(page, dict), page
        nodes = page.get("nodes")
        assert isinstance(nodes, list), page
        self.refs, self.options = {}, {}
        for node in nodes:
            assert isinstance(node, dict)
            name, ref, role = node.get("name"), node.get("ref"), node.get("role")
            if isinstance(name, str) and isinstance(ref, str):
                key = f"{role}:{name.strip().rstrip(' *')}"
                self.refs.setdefault(key, ref)
                options = node.get("options")
                if isinstance(options, list):
                    self.options[key] = [o for o in options if isinstance(o, str)]
        return self.refs

    def ref(self, label: str, role: str | None = None) -> str:
        """The ref of the node named ``label`` (and of ``role``; headings never count)."""
        for key, ref in self.refs.items():
            node_role, name = key.split(":", 1)
            if name == label and node_role != "heading" and role in {None, node_role}:
                return ref
        msg = f"no node {role}:{label} in {sorted(self.refs)}"
        raise AssertionError(msg)

    async def act(
        self, label: str, action: str, value: str | None = None, *, role: str | None = None
    ) -> JsonValue:
        args: dict[str, JsonValue] = {"target": self.ref(label, role), "action": action}
        if value is not None:
            args["value"] = value
        if action == "upload":
            args["artifact"] = "resume"
        return await self.call(ToolName.ACT, args)

    async def lookup(self, question: str, options: list[str] | None = None) -> str | None:
        """``lookup_answer`` for ``question``: the answer as form text, or None."""
        args: dict[str, JsonValue] = {"question": {"text": question}}
        if options:
            args["question"] = {"text": question, "options": list(options)}
        reply = await self.call(ToolName.LOOKUP_ANSWER, args)
        assert isinstance(reply, dict), reply
        answer = reply.get("answer")
        if not isinstance(answer, dict):
            return None
        value = answer.get("value")
        if isinstance(value, bool):
            return "Yes" if value else "No"
        if isinstance(value, int | float):
            return str(int(value)) if float(value).is_integer() else str(value)
        if isinstance(value, list):
            return ", ".join(str(v) for v in value)
        return str(value) if value is not None else None

    async def fill_personal(self) -> None:
        await self.observe()
        for label, value in _PERSONAL.items():
            reply = await self.act(label, "type", value)
            _ok(reply)
        await self.act("Next", "click", role="button")

    async def upload_resume(self) -> None:
        await self.observe()
        reply = await self.act("Resume (PDF or DOCX)", "upload", role="file")
        _ok(reply)
        await self.act("Next", "click", role="button")

    async def answer_questions(self) -> None:
        """Answer the required questions with ``lookup_answer`` only (BF11)."""
        refs = await self.observe()
        for key in list(refs):
            role, label = key.split(":", 1)
            if role == "combobox" and label.startswith(("Are you legally", "Notice period")):
                options = [o for o in self.options.get(key, []) if o != "Select an option"]
                text = await self.lookup(label, options)
                assert text is not None, label
                choice = next(o for o in options if o.lower().startswith(text.lower()))
                reply = await self.act(label, "select", choice)
                _ok(reply)
            elif role == "spinbutton":
                text = await self.lookup(label)
                assert text is not None, label
                reply = await self.act(label, "type", text)
                _ok(reply)
        text = await self.lookup("Will you now or in the future require visa sponsorship?")
        assert text is not None
        reply = await self.act(text, "check", role="radio")
        _ok(reply)


type Play = Callable[[ModelTools], Awaitable[None]]


def _ok(reply: JsonValue) -> None:
    assert isinstance(reply, dict), reply
    assert reply.get("ok"), reply


async def _captcha_play(model: ModelTools) -> None:
    """Fill the first step and press Next; the page then shows the CAPTCHA, and a model
    that looks again gets a tool error."""
    await model.call(ToolName.GET_JOB)
    await model.fill_personal()
    await model.call(ToolName.OBSERVE)


@dataclass
class ScriptedApplyRun:
    """A :class:`BrainDriver`: prepare steps come from ``fake``; an apply step plays
    ``play`` (a scripted model) through the engine's tools with its own job token."""

    fake: FakeDriver
    engine: Engine | None = None
    replies: list[tuple[ToolName, JsonValue]] = field(
        default_factory=list[tuple[ToolName, JsonValue]]
    )
    apply_specs: list[StepSpec] = field(default_factory=list[StepSpec])
    play: Play = _captcha_play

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
            await self.play(ModelTools(self, engine, ctx))
        finally:
            engine.access.release(grant)
        return StepResult.ok(None, text="done", usage=Usage(turns=len(self.replies) + 1))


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
    replies = [reply for _, reply in driver.replies if isinstance(reply, dict)]
    # The CAPTCHA is reported where the browser met it (an act's "stop" or the
    # observe's error) ...
    assert any(
        "captcha" in str(reply.get("detail", "")) or reply.get("error") == "blocked"
        for reply in replies
    ), driver.replies
    # ... and every later step is refused at once, so the run stops (T7).
    errors = [
        reply.get("error")
        for name, reply in driver.replies
        if name is ToolName.OBSERVE and isinstance(reply, dict) and "error" in reply
    ]
    assert all(error in {"blocked", "parked"} for error in errors), driver.replies
    assert result.status is JobRunStatus.PARKED, result.model_dump_json()
    assert result.park_reason is ParkReason.CAPTCHA
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is LifecycleState.PREPARED
    assert stored.parked is not None
    assert stored.parked.reason is ParkReason.CAPTCHA  # not low_confidence (BF5, H9)
    # The engine's own finding is kept whole: what to do and where to resume (H9).
    assert stored.parked.action == "none: the engine retries after a rest, then skips the job"
    assert stored.parked.step == "apply"
    assert world.accepted() == 0
    key = IdempotencyKey.for_submit(MEMBER, opp.id)
    assert await world.engine.policy.key_status(MEMBER, key) is None


# --------------------------------------------------------------------------- QA1: provenance


async def _invent_answers(model: ModelTools) -> None:
    """A model that guesses: it types answers no saved answer gives, without
    ``lookup_answer``, then stops (as a run would after the refusal)."""
    await model.call(ToolName.GET_JOB)
    await model.fill_personal()
    await model.upload_resume()
    await model.observe()
    await model.act("Total years of professional experience", "type", "7")
    await model.act(
        "Why do you want to join Acme? (optional)", "type", "I have loved Acme since childhood."
    )


async def test_tier2_invented_answers_are_refused_and_the_job_parks_needs_answer(
    tier2_world: tuple[World, ScriptedApplyRun],
) -> None:
    world, driver = tier2_world
    driver.play = _invent_answers
    opp = await world.eligible(Scenario.STANDARD)
    world.script_prepare()

    result = await world.run(opp.id)

    refused = [
        reply
        for name, reply in driver.replies
        if name is ToolName.ACT and isinstance(reply, dict) and reply.get("refused")
    ]
    assert [r.get("refused") for r in refused] == ["untraced_answer", "untraced_answer"]
    # The contact details typed on the first step were traced (ON3): no refusal there.
    assert result.status is JobRunStatus.PARKED, result.model_dump_json()
    assert result.park_reason is ParkReason.NEEDS_ANSWER
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.parked is not None
    assert stored.parked.reason is ParkReason.NEEDS_ANSWER
    assert "Total years of professional experience" in stored.parked.detail
    assert world.accepted() == 0
    assert (
        await world.engine.policy.key_status(MEMBER, IdempotencyKey.for_submit(MEMBER, opp.id))
        is None
    )


# --------------------------------------------------------------------------- BF4: fill_otp


async def _apply_with_otp(model: ModelTools) -> None:
    """The whole testbed flow through the engine tools: answers from ``lookup_answer``,
    the emailed code typed by the engine (``fill_otp``), Submit through the gate."""
    await model.call(ToolName.GET_JOB)
    await model.fill_personal()
    await model.upload_resume()
    await model.answer_questions()
    await model.act("Next", "click", role="button")
    await model.observe()
    otp = await model.call(ToolName.FILL_OTP, {"target": model.ref("Verification code")})
    assert isinstance(otp, dict), otp
    assert otp.get("status") == "filled", otp
    await model.act("Verify code", "click", role="button")
    await model.observe()
    await model.call(
        ToolName.SUBMIT_APPLICATION, {"target": model.ref("Submit application", "button")}
    )


async def test_tier2_fill_otp_types_the_emailed_code_and_the_application_goes_out(
    tier2_world: tuple[World, ScriptedApplyRun],
) -> None:
    world, driver = tier2_world
    driver.play = _apply_with_otp
    opp = await world.eligible(Scenario.STANDARD)
    world.script_prepare()

    result = await world.run(opp.id)

    assert result.status is JobRunStatus.SUBMITTED, (result.model_dump_json(), driver.replies)
    assert world.accepted() == 1
    code = world.testbed.state.latest_code("asha.test@example.com")
    assert code is not None
    # The code went from the fake mailbox into the form inside the engine: never to the
    # model (B4, SEC1).
    assert all(code not in str(reply) for _, reply in driver.replies)
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is LifecycleState.SUBMITTED


# --------------------------------------------------------------------------- R1/A8: backstop


async def _press_the_hidden_submit(model: ModelTools) -> None:
    await model.call(ToolName.GET_JOB)
    await model.fill_personal()
    await model.upload_resume()
    await model.answer_questions()
    await model.act(
        "Next", "click", role="button"
    )  # on this posting, "Next" finishes the application


async def test_tier2_hidden_submit_for_a_non_latin_company_consumes_the_key(
    tier2_world: tuple[World, ScriptedApplyRun],
) -> None:
    world, driver = tier2_world
    driver.play = _press_the_hidden_submit
    posting = world.posting(Scenario.HIDDEN_SUBMIT).model_copy(update={"company": "株式会社テスト"})
    created = await world.engine.store.upsert_posting(MEMBER, posting)
    decision = ScreeningDecision(eligible=True, outcome=LifecycleState.SCREENED_ELIGIBLE)
    opp = await world.engine.store.record_screening(MEMBER, created.opportunity.id, decision)
    world.script_prepare()

    result = await world.run(opp.id)

    assert result.status is JobRunStatus.SUBMITTED_UNPLANNED, (
        result.model_dump_json(),
        driver.replies[-3:],
    )
    key = IdempotencyKey.for_submit(MEMBER, opp.id)
    assert await world.engine.policy.key_status(MEMBER, key) == "done"
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is LifecycleState.SUBMITTED_UNPLANNED
    assert world.accepted() == 1
    again = await world.run(opp.id)
    assert again.status is JobRunStatus.SKIPPED
    assert world.attempts() == 1


async def test_tier2_dry_run_stops_ready_before_sending_a_step(
    tier2_world: tuple[World, ScriptedApplyRun],
) -> None:
    """H4 on tier 2: the model's "Next" on the hidden-submit posting is not sent; the run
    ends ready at that step (engine-observed), not parked as low confidence."""
    world, driver = tier2_world
    world.configure(dry_run=True)
    opp = await world.eligible(Scenario.HIDDEN_SUBMIT)
    world.script_prepare()

    result = await world.run(opp.id)

    assert result.status is JobRunStatus.READY, (result.model_dump_json(), driver.replies[-3:])
    assert "not sent" in result.detail
    assert world.accepted() == 0
    assert world.attempts() == 0
    key = IdempotencyKey.for_submit(MEMBER, opp.id)
    assert await world.engine.policy.key_status(MEMBER, key) is None
