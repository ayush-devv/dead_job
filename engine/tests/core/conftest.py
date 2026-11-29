"""Fixtures for the core module tests: databases, clocks, configs, an in-memory keyring.

No test here touches the real OS keychain, the network or a real model.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import keyring
import keyring.backend
import pytest
from keyring.errors import PasswordDeleteError

from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.store.db import Database


class MutableClock:
    """A controllable clock for policy tests (aware UTC datetimes)."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        """Move forward by ``timedelta(**delta)``."""
        self.now += timedelta(**delta)


class MemoryKeyring(keyring.backend.KeyringBackend):
    """An in-memory keyring backend so tests never touch the real OS keychain."""

    priority = 1.0  # pyright: ignore[reportAssignmentType, reportIncompatibleMethodOverride]

    def __init__(self) -> None:
        super().__init__()
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.store:
            raise PasswordDeleteError(username)
        del self.store[(service, username)]


@pytest.fixture
def clock() -> MutableClock:
    """A clock at 2026-11-30 10:00 UTC (15:30 in Asia/Kolkata), a Monday."""
    return MutableClock(datetime(2026, 11, 30, 10, 0, tzinfo=UTC))


@pytest.fixture
def memory_keyring() -> Iterator[MemoryKeyring]:
    """Install an in-memory keyring as the global backend for the test."""
    previous = keyring.get_keyring()
    backend = MemoryKeyring()
    keyring.set_keyring(backend)
    yield backend
    keyring.set_keyring(previous)


@pytest.fixture
async def db(sqlite_path: Path) -> AsyncGenerator[Database]:
    """A fresh SQLite database with every table created."""
    database = Database.for_sqlite_file(sqlite_path)
    await database.create_all()
    yield database
    await database.dispose()


@pytest.fixture
async def db2(db: Database, sqlite_path: Path) -> AsyncGenerator[Database]:
    """A second, independent engine on the same SQLite file (another process/worker)."""
    del db
    database = Database.for_sqlite_file(sqlite_path)
    yield database
    await database.dispose()


@pytest.fixture
def bob_config() -> SnoozeHireConfig:
    """A second synthetic member for isolation tests."""
    return SnoozeHireConfig(member_id="bob", timezone="UTC")
