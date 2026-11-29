"""Versioned, member-scoped fact-bank and profile storage (ON11, C10, TM2)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from snoozehire.contracts.errors import MemberScopeViolation, NotFound
from snoozehire.contracts.resume import FactBank, FactBankProvider, FactKind, Profile
from snoozehire.profile import (
    FileFactBankProvider,
    FileProfileStore,
    InMemoryFactBankProvider,
    InMemoryProfileStore,
    updated_fact,
    with_fact,
    without_fact,
)
from snoozehire.profile.store import member_dir

from .conftest import fact, rich_bank


@pytest.fixture(params=["file", "memory"])
def provider(request: pytest.FixtureRequest, tmp_path: Path) -> FactBankProvider:
    if request.param == "file":
        return FileFactBankProvider(tmp_path)
    return InMemoryFactBankProvider()


async def test_versions_increase_and_old_ones_stay(provider: FactBankProvider) -> None:
    assert isinstance(provider, FactBankProvider)
    assert await provider.latest("asha") is None
    first = await provider.save(rich_bank(version=7))
    assert first.version == 1
    edited = updated_fact(
        first, "bullet-1", text="Built a FastAPI service for 2,000 requests per second"
    )
    second = await provider.save(edited)
    assert second.version == 2
    latest = await provider.latest("asha")
    assert latest is not None
    assert latest.version == 2
    old = await provider.get("asha", 1)
    assert old is not None
    bullet = old.get("bullet-1")
    assert bullet is not None
    assert bullet.text == "Built a FastAPI service handling 2,000 requests per second"
    assert await provider.get("asha", 9) is None


async def test_members_are_isolated(provider: FactBankProvider) -> None:
    await provider.save(rich_bank(member_id="asha"))
    await provider.save(rich_bank(member_id="ravi"))
    asha = await provider.latest("asha")
    assert asha is not None
    assert asha.member_id == "asha"
    assert asha.version == 1


async def test_concurrent_saves_get_distinct_versions(tmp_path: Path) -> None:
    provider = FileFactBankProvider(tmp_path)
    saved = await asyncio.gather(*(provider.save(rich_bank()) for _ in range(5)))
    assert sorted(b.version for b in saved) == [1, 2, 3, 4, 5]


async def test_file_layout(tmp_path: Path) -> None:
    await FileFactBankProvider(tmp_path).save(rich_bank())
    assert (tmp_path / "asha" / "fact_bank" / "v0001.json").is_file()
    assert not list((tmp_path / "asha" / "fact_bank").glob(".v0001*"))


@pytest.mark.parametrize("bad", ["../evil", "a/b", "..", "", "a:b", "x" * 200])
def test_member_dir_refuses_unsafe_ids(tmp_path: Path, bad: str) -> None:
    with pytest.raises(MemberScopeViolation):
        member_dir(tmp_path, bad)


async def test_profile_store_versions(tmp_path: Path, asha_profile: Profile) -> None:
    for store in (FileProfileStore(tmp_path), InMemoryProfileStore()):
        first = await store.save(asha_profile)
        second = await store.save(first.model_copy(update={"notice_period_days": 60}))
        assert (first.version, second.version) == (1, 2)
        latest = await store.latest("asha")
        assert latest is not None
        assert latest.notice_period_days == 60
        old = await store.get("asha", 1)
        assert old is not None
        assert old.notice_period_days == 30
        assert await store.get("asha", 5) is None


def test_with_and_without_fact() -> None:
    bank = rich_bank()
    added = with_fact(
        bank, fact("bullet-9", FactKind.BULLET, "Ran on-call rotations", parent_id="role-1")
    )
    assert added.get("bullet-9") is not None
    with pytest.raises(NotFound):
        with_fact(bank, fact("bullet-10", FactKind.BULLET, "x", parent_id="role-404"))
    with pytest.raises(ValueError, match="duplicate"):
        with_fact(bank, fact("bullet-1", FactKind.BULLET, "dup"))
    with pytest.raises(ValueError, match="cascade"):
        without_fact(bank, "role-1")
    removed = without_fact(bank, "role-1", cascade=True)
    assert {"role-1", "bullet-1", "bullet-2", "bullet-3"}.isdisjoint(removed.ids)
    assert "role-2" in removed.ids
    with pytest.raises(NotFound):
        without_fact(bank, "nope")


def test_updated_fact_rules() -> None:
    bank = rich_bank()
    with pytest.raises(ValueError, match="id"):
        updated_fact(bank, "bullet-1", id="new")
    with pytest.raises(NotFound):
        updated_fact(bank, "missing", text="x")
    changed = updated_fact(bank, "skill-docker", years=2.0)
    docker = changed.get("skill-docker")
    assert docker is not None
    assert docker.years == 2.0
    assert isinstance(changed, FactBank)
