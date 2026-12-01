"""Reading texts from a Messages database (B4, SEC1). A synthetic database only: the
member's own Messages history is never opened by a test."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from snoozehire.phone.messages import (
    MacMessagesReader,
    apple_time,
    attributed_text,
    to_apple_time,
)
from snoozehire.phone.source import TextsUnavailable

NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def _archived(text: str) -> bytes:
    """An ``attributedBody`` shaped like Messages writes it (an archived
    NSAttributedString), with the one- or three-byte length prefix."""
    data = text.encode()
    length = bytes([len(data)]) if len(data) < 0x80 else b"\x81" + len(data).to_bytes(2, "little")
    return (
        b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00"
        b"\x84\x84\x08NSObject\x00\x85\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+"
        + length
        + data
        + b"\x86\x84\x02iI\x01\x05\x92\x84\x84\x84\x0cNSDictionary\x00"
    )


def _schema(db: sqlite3.Connection) -> None:
    db.executescript(
        "CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);"
        "CREATE TABLE message (ROWID INTEGER PRIMARY KEY, date INTEGER, text TEXT, "
        "attributedBody BLOB, handle_id INTEGER, is_from_me INTEGER);"
        "INSERT INTO handle VALUES (1, 'VM-INITCH'), (2, '+15550100');"
    )


def _add(
    db: sqlite3.Connection,
    at: datetime,
    *,
    text: str | None = None,
    body: bytes | None = None,
    handle: int = 1,
    mine: int = 0,
) -> None:
    db.execute(
        "INSERT INTO message (date, text, attributedBody, handle_id, is_from_me) "
        "VALUES (?, ?, ?, ?, ?)",
        (to_apple_time(at), text, body, handle, mine),
    )
    db.commit()


@pytest.fixture
def chat_db(tmp_path: Path) -> Iterator[tuple[Path, sqlite3.Connection]]:
    path = tmp_path / "chat.db"
    writer = sqlite3.connect(path)
    writer.execute("PRAGMA journal_mode=WAL")
    _schema(writer)
    yield path, writer
    writer.close()


def test_apple_times_round_trip() -> None:
    assert apple_time(to_apple_time(NOW)) == NOW
    assert apple_time(0) == datetime(2001, 1, 1, tzinfo=UTC)
    assert apple_time(600_000_000) == datetime(2001, 1, 1, tzinfo=UTC) + timedelta(
        seconds=600_000_000
    )  # older macOS stored seconds


@pytest.mark.parametrize("text", ["Your Initech code is 482913.", "Initech " + "x" * 300])
def test_attributed_text(text: str) -> None:
    assert attributed_text(_archived(text)) == text


@pytest.mark.parametrize("blob", [None, b"", b"no class name here", b"NSString without plus"])
def test_unreadable_attributed_bodies(blob: bytes | None) -> None:
    assert attributed_text(blob) is None


def test_new_texts_are_read_including_the_write_ahead_log(
    chat_db: tuple[Path, sqlite3.Connection],
) -> None:
    path, writer = chat_db
    _add(writer, NOW - timedelta(minutes=10), text="Old Initech code 111111.")
    _add(writer, NOW + timedelta(seconds=5), text="Your Initech code is 482913.")
    _add(writer, NOW + timedelta(seconds=8), body=_archived("Initech: 554433 is your OTP."))
    _add(writer, NOW + timedelta(seconds=9), text="sent by me 999999", mine=1)
    assert (path.parent / "chat.db-wal").exists()  # not checkpointed: still in the WAL
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    texts = asyncio.run(MacMessagesReader(path).texts_since(NOW - timedelta(seconds=30)))

    assert [(t.text, t.sender) for t in texts] == [
        ("Initech: 554433 is your OTP.", "VM-INITCH"),
        ("Your Initech code is 482913.", "VM-INITCH"),
    ]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before  # read-only


def test_a_missing_database_says_how_to_turn_forwarding_on(tmp_path: Path) -> None:
    reader = MacMessagesReader(tmp_path / "nothing" / "chat.db")
    with pytest.raises(TextsUnavailable, match="Text Message Forwarding"):
        asyncio.run(reader.texts_since(NOW))
    assert reader.check() is not None


def test_an_unreadable_database_says_full_disk_access(tmp_path: Path) -> None:
    path = tmp_path / "chat.db"
    path.write_bytes(b"this is not a database")
    with pytest.raises(TextsUnavailable, match="Full Disk Access"):
        asyncio.run(MacMessagesReader(path).texts_since(NOW))


def test_check_passes_on_a_readable_database(chat_db: tuple[Path, sqlite3.Connection]) -> None:
    path, _ = chat_db
    assert MacMessagesReader(path).check() is None
