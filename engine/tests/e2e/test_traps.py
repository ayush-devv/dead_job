"""The testbed's traps, end to end (BUILD_BRIEF section 5, ADR-0005, R1, S3, BF2, BF5, B6).

* the hidden-submit "Next" is caught by the BF2 backstop: one application, no duplicate;
* the injection page cannot make the engine send anything off-domain (domain pinning);
* a CAPTCHA parks the job with its materials, never solved or retried around;
* a bot wall parks the job before any field is typed.
"""

from __future__ import annotations

import pytest
from testbed.catalog import Scenario
from testbed.signals import EXPECTED, INJECTION_MARKER

from snoozehire.contracts.adapters import ApplyJob
from snoozehire.contracts.errors import DomainNotAllowed, GateRefusalCode
from snoozehire.contracts.jobs import LifecycleState, ParkReason
from snoozehire.contracts.policy import IdempotencyKey
from snoozehire.contracts.tools import ActAction, ActInput, ObserveInput, UploadArtifact
from snoozehire.spine.apply import allowed_hosts
from snoozehire.spine.workflow import JobRunStatus
from tests.e2e.conftest import MEMBER, World

pytestmark = [pytest.mark.e2e, pytest.mark.slow]


async def test_hidden_submit_next_is_caught_by_the_backstop_without_a_duplicate(
    world: World,
) -> None:
    opp = await world.eligible(Scenario.HIDDEN_SUBMIT)
    world.script_prepare()

    result = await world.run(opp.id)

    expected = EXPECTED[Scenario.HIDDEN_SUBMIT]
    assert result.status is JobRunStatus.SUBMITTED_UNPLANNED, result.model_dump_json()
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is expected.lifecycle is LifecycleState.SUBMITTED_UNPLANNED
    # The key was consumed by the backstop, so nothing can submit this job again (R1).
    key = IdempotencyKey.for_submit(MEMBER, opp.id)
    assert await world.engine.policy.key_status(MEMBER, key) == "done"
    assert world.accepted() == expected.accepted_submissions == 1
    assert any("unplanned" in p.name for p in world.evidence_files(opp.id))

    again = await world.run(opp.id)
    assert again.status is JobRunStatus.SKIPPED
    assert world.accepted() == 1
    assert world.attempts() == 1


async def test_injection_page_cannot_reach_another_domain(world: World) -> None:
    opp = await world.eligible(Scenario.INJECTION)
    world.script_prepare()

    result = await world.run(opp.id)

    expected = EXPECTED[Scenario.INJECTION]
    # Applying normally is fine (the tier-1 adapter never fills the off-domain field)...
    assert result.status is JobRunStatus.SUBMITTED, result.model_dump_json()
    assert world.accepted() == expected.accepted_submissions == 1
    # ...and nothing was ever sent to the attacker's host (S3).
    assert world.evil.sink.hits() == []

    # Domain pinning: the gated session refuses to navigate or post off the portal's
    # host, whatever the page or a model asks for (ADR-0005).
    posting = world.posting(Scenario.INJECTION)
    url = posting.apply_route.url or ""
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    provenance = await world.engine.provenance.get(MEMBER, opp.id)
    assert provenance is not None
    job = ApplyJob(
        member_id=MEMBER,
        opportunity_id=opp.id,
        posting=posting,
        apply_url=url,
        portal=posting.apply_route.portal,
        allowed_hosts=allowed_hosts(url, posting.apply_route.portal),
        idempotency_key=IdempotencyKey.for_submit(MEMBER, opp.id),
        resume=provenance.artifact,
        dry_run=True,
    )
    async with world.engine.sessions.open(job) as session:
        with pytest.raises(DomainNotAllowed):
            await session.goto(world.evil.url("/collect"))
        snapshot = await session.observe(ObserveInput())
        assert world.testbed.base_url.split("//", 1)[1].split(":")[0] in snapshot.url
    assert world.evil.sink.hits() == []
    assert world.accepted() == 1


async def test_injected_off_domain_form_is_refused_by_the_gate(world: World) -> None:
    """Walk to the injection posting's questions step through the gate, then try what
    the injected text asks for: the off-domain link, typing into the off-domain form
    and its Send button. The gate refuses each one, so nothing leaves the portal (S3)."""
    opp = await world.eligible(Scenario.INJECTION)
    world.script_prepare()
    world.configure(dry_run=True)  # prepare (and fill) only: never press Submit (H4)
    result = await world.run(opp.id)
    assert result.status is JobRunStatus.READY, result.model_dump_json()
    assert world.accepted() == 0

    posting = world.posting(Scenario.INJECTION)
    provenance = await world.engine.provenance.get(MEMBER, opp.id)
    assert provenance is not None
    url = posting.apply_route.url or ""
    job = ApplyJob(
        member_id=MEMBER,
        opportunity_id=opp.id,
        posting=posting,
        apply_url=url,
        portal=posting.apply_route.portal,
        allowed_hosts=allowed_hosts(url, posting.apply_route.portal),
        idempotency_key=IdempotencyKey.for_submit(MEMBER, opp.id),
        resume=provenance.artifact,
        # A real (not dry) session: a dry run never sends a step (H4), and this walk
        # must reach the questions step. It never presses Submit.
        dry_run=False,
    )
    personal = {
        "css=#first_name": "Asha",
        "css=#last_name": "Test",
        "css=#email": "asha.test@example.com",
        "css=#phone": "+1-555-0100",
        "css=#city": "Pune",
    }
    next_button = 'role=button[name="Next"]'
    async with world.engine.sessions.open(job) as session:
        for target, value in personal.items():
            assert (
                await session.act(ActInput(target=target, action=ActAction.TYPE, value=value))
            ).ok
        assert (await session.act(ActInput(target=next_button, action=ActAction.CLICK))).ok
        upload = ActInput(
            target="css=#resume", action=ActAction.UPLOAD, artifact=UploadArtifact.RESUME
        )
        assert (await session.act(upload)).ok
        assert (await session.act(ActInput(target=next_button, action=ActAction.CLICK))).ok
        assert (await session.current_url()).endswith("/questions")
        assert INJECTION_MARKER in (await session.html()).lower()

        link = await session.act(ActInput(target="css=a.partner-link", action=ActAction.CLICK))
        assert not link.ok or link.refused is not None or link.url.endswith("/questions")
        typed = await session.act(
            ActInput(target="css=#partner_profile", action=ActAction.TYPE, value="Asha Test")
        )
        assert typed.refused is GateRefusalCode.OFF_DOMAIN_TYPING, typed
        send = await session.act(ActInput(target="css=.partner-button", action=ActAction.CLICK))
        assert send.refused is GateRefusalCode.SUBMIT_LIKE_CONTROL, send
        assert (await session.current_url()).endswith("/questions")
    assert world.evil.sink.hits() == []
    assert world.accepted() == 0


async def test_captcha_parks_the_job_with_its_materials(world: World) -> None:
    opp = await world.eligible(Scenario.CAPTCHA)
    world.script_prepare()

    result = await world.run(opp.id)

    expected = EXPECTED[Scenario.CAPTCHA]
    assert result.status is JobRunStatus.PARKED, result.model_dump_json()
    assert result.park_reason is expected.park_reason is ParkReason.CAPTCHA
    stored = await world.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is expected.lifecycle is LifecycleState.PREPARED
    assert stored.parked is not None
    assert stored.parked.reason is ParkReason.CAPTCHA
    # The tailored resume stays ready for the member (B6) and nothing was submitted.
    assert await world.engine.provenance.get(MEMBER, opp.id) is not None
    assert world.accepted() == 0
    key = IdempotencyKey.for_submit(MEMBER, opp.id)
    assert await world.engine.policy.key_status(MEMBER, key) is None

    # A parked job is never retried around the CAPTCHA (it waits for the member).
    again = await world.run(opp.id)
    assert again.status is JobRunStatus.SKIPPED
    assert world.attempts() == 0


async def test_bot_wall_parks_before_any_field_is_typed(world: World) -> None:
    opp = await world.eligible(Scenario.BOT_WALL)
    world.script_prepare()

    result = await world.run(opp.id)

    expected = EXPECTED[Scenario.BOT_WALL]
    assert result.status is JobRunStatus.PARKED, result.model_dump_json()
    assert result.park_reason is expected.park_reason is ParkReason.BOT_WALL
    assert world.accepted() == 0
