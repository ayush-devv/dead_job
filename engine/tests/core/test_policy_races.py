"""Concurrent writers from two engines (two processes) never crash or duplicate rows, and
a submit stuck in flight after a crash can be recovered (R1, H3, H7, SEC1)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from snoozehire.config import StaticConfigProvider
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.errors import IdempotencyConflict
from snoozehire.contracts.policy import IdempotencyKey, ModuleName, PauseReason, SideEffectOutcome
from snoozehire.contracts.resume import Profile
from snoozehire.policy import AutoPause, SqlPolicyService
from snoozehire.store import MemberScope
from snoozehire.store.db import Database
from snoozehire.store.models import AdapterStatusRow, KillSwitchRow, PauseRow, SecretRow
from snoozehire.vault import EncryptedSecretStore, KeyEncryptionKey, secret_ref
from tests.core.conftest import MutableClock
from tests.core.test_policy import ASHA, submit


def _configs() -> StaticConfigProvider:
    return StaticConfigProvider([SnoozeHireConfig(member_id=ASHA, timezone="UTC")])


async def _count(db: Database, model: type[object]) -> int:
    async with db.session() as session:
        return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


async def test_concurrent_pauses_make_one_row(
    db: Database, db2: Database, clock: MutableClock
) -> None:
    a = SqlPolicyService(db, _configs(), clock=clock)
    b = SqlPolicyService(db2, _configs(), clock=clock)
    for _ in range(10):  # resume deletes the row, so every round races on a fresh insert
        await asyncio.gather(
            *(
                (a if i % 2 else b).pause(ASHA, ModuleName.APPLY, PauseReason.ADAPTER_FAILURES)
                for i in range(8)
            )
        )
        assert await _count(db, PauseRow) == 1
        await a.resume(ASHA, ModuleName.APPLY)
    await b.pause(ASHA, ModuleName.APPLY, PauseReason.ADAPTER_FAILURES)
    assert await a.paused_reason(ASHA, ModuleName.APPLY) is PauseReason.ADAPTER_FAILURES


async def test_concurrent_first_kill_switch_engage(
    db: Database, db2: Database, clock: MutableClock
) -> None:
    """The CLI and the console pressing stop at the same moment both succeed."""
    a = SqlPolicyService(db, _configs(), clock=clock)
    b = SqlPolicyService(db2, _configs(), clock=clock)
    states = await asyncio.gather(
        a.kill_switch.engage(member_id=None, reason="cli", actor="cli"),
        b.kill_switch.engage(member_id=None, reason="console", actor="admin:asha"),
    )
    assert all(s.engaged for s in states)
    assert await _count(db, KillSwitchRow) == 1
    assert await a.kill_switch.is_engaged(ASHA)


async def test_concurrent_adapter_failures(
    db: Database, db2: Database, clock: MutableClock
) -> None:
    policy_a = SqlPolicyService(db, _configs(), clock=clock)
    policy_b = SqlPolicyService(db2, _configs(), clock=clock)
    a = AutoPause(policy_a, db, _configs(), clock=clock)
    b = AutoPause(policy_b, db2, _configs(), clock=clock)
    await asyncio.gather(
        *((a if i % 2 else b).record_adapter_result(ASHA, "lever", ok=False) for i in range(6))
    )
    assert await _count(db, AdapterStatusRow) == 1
    assert await a.adapter_status("lever") == "degraded"


async def test_concurrent_secret_puts_for_a_new_member(
    db: Database, db2: Database, tmp_path: Path
) -> None:
    kek = KeyEncryptionKey.create(tmp_path / "kek.key")
    stores = [EncryptedSecretStore(db, kek), EncryptedSecretStore(db2, kek)]
    ref = secret_ref(ASHA, "claude/token")
    await asyncio.gather(*(stores[i % 2].put(ref, SecretStr(f"v{i}")) for i in range(6)))
    assert await _count(db, SecretRow) == 1
    assert (await stores[0].get(ref)).get_secret_value().startswith("v")


async def test_concurrent_profile_and_contact_writes(
    db: Database, db2: Database, asha_profile: Profile
) -> None:
    scopes = [MemberScope(db, ASHA), MemberScope(db2, ASHA)]
    saved = await asyncio.gather(*(scopes[i % 2].profiles.save(asha_profile) for i in range(4)))
    assert sorted(p.version for p in saved) == [1, 2, 3, 4]
    ids = await asyncio.gather(*(scopes[i % 2].contacts.upsert("hr@example.com") for i in range(4)))
    assert len(set(ids)) == 1


async def test_a_submit_stuck_in_flight_can_be_recovered(
    db: Database, sqlite_path: Path, clock: MutableClock
) -> None:
    """H3: the process died after authorize; the next run finds the grant by its key,
    re-checks (BF2) and resolves it instead of submitting twice."""
    await SqlPolicyService(db, _configs(), clock=clock).authorize(submit("opp-1"))
    restarted_db = Database.for_sqlite_file(sqlite_path)
    try:
        policy = SqlPolicyService(restarted_db, _configs(), clock=clock)
        key = IdempotencyKey.for_submit(ASHA, "opp-1")
        assert await policy.key_status(ASHA, key) == "reserved"
        with pytest.raises(IdempotencyConflict):
            await policy.authorize(submit("opp-1"))
        stuck = await policy.authorization_for_key(ASHA, key)
        assert stuck is not None
        assert await policy.authorization_for_key("bob", key) is None
        await policy.complete(stuck, SideEffectOutcome.NOT_PERFORMED)  # re-check: no confirmation
        assert await policy.key_status(ASHA, key) is None
        retry = await policy.authorize(submit("opp-1"))
        await policy.complete(retry, SideEffectOutcome.DONE)
        assert await policy.key_status(ASHA, key.value) == "done"
    finally:
        await restarted_db.dispose()
