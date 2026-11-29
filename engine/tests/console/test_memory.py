"""In-memory member directory and config store (TM2, TM6, G1)."""

from __future__ import annotations

import pytest

from snoozehire.console.memory import InMemoryConfigStore, InMemoryMemberDirectory
from snoozehire.contracts.config import MemberInfo, ServerConfig, SnoozeHireConfig
from tests.console.conftest import ADMIN, ASHA, BO


async def test_directory_from_server_config() -> None:
    directory = InMemoryMemberDirectory.from_server_config(ServerConfig(members=[BO, ASHA, ADMIN]))
    assert [m.id for m in await directory.list_members()] == ["admin", "asha", "bo"]
    assert await directory.get("asha") == ASHA
    assert await directory.get("nobody") is None
    assert await directory.by_login("  ASHA.TEST@example.com ") == ASHA
    assert await directory.by_login("") is None
    assert await directory.by_login("nobody@example.com") is None


async def test_directory_save_rejects_shared_login() -> None:
    directory = InMemoryMemberDirectory([ASHA])
    with pytest.raises(ValueError, match="already belongs"):
        await directory.save(
            MemberInfo(id="copy", display_name="Copy", tailscale_login=ASHA.tailscale_login)
        )
    renamed = ASHA.model_copy(update={"display_name": "Asha T."})
    assert await directory.save(renamed) == renamed
    assert (await directory.get("asha")) == renamed


async def test_config_store_round_trip() -> None:
    store = InMemoryConfigStore()
    assert await store.load("asha") is None
    config = SnoozeHireConfig(member_id="asha")
    await store.save(config)
    assert await store.load("asha") == config
    assert await store.load("bo") is None
