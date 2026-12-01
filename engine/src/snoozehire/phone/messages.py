"""Texts forwarded from the member's iPhone into this Mac's Messages app (B4, SEC1).

Set up once: on the iPhone, Settings → Apps → Messages → Text Message Forwarding → this
Mac. Messages keeps every text in ``~/Library/Messages/chat.db``, which macOS shows only
to apps with Full Disk Access, so the app that runs SnoozeHire (the terminal it was
started from, or the Python a login item runs) needs it: System Settings → Privacy &
Security → Full Disk Access.

The database is opened read-only (``mode=ro``; never ``immutable``, which would skip the
write-ahead log where the newest texts are), only texts received after the code request
are read, and nothing is written, copied or logged.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.request import pathname2url

from .codes import TextMessage
from .source import TextsUnavailable

__all__ = [
    "DEFAULT_MESSAGES_DB",
    "MacMessagesReader",
    "apple_time",
    "attributed_text",
    "to_apple_time",
]

DEFAULT_MESSAGES_DB = Path.home() / "Library" / "Messages" / "chat.db"
_APPLE_EPOCH = datetime(2001, 1, 1, tzinfo=UTC)
_NANOSECOND_DATES = 10**11
"""Messages stores nanoseconds since 2001 (older macOS: seconds); anything above this
is nanoseconds."""
_QUERY = (
    "SELECT m.date, m.text, m.attributedBody, COALESCE(h.id, '') "
    "FROM message AS m LEFT JOIN handle AS h ON h.ROWID = m.handle_id "
    "WHERE m.is_from_me = 0 AND m.date >= ? "
    "ORDER BY m.date DESC LIMIT 25"
)
_NO_ACCESS = (
    "macOS does not let SnoozeHire read Messages: give Full Disk Access to the app that "
    "runs it (System Settings → Privacy & Security → Full Disk Access)"
)
_NO_DATABASE = (
    "no Messages history on this Mac: turn on Text Message Forwarding to this Mac on "
    "the iPhone (Settings → Apps → Messages)"
)


def apple_time(value: int) -> datetime:
    """A Messages ``date`` as an aware datetime."""
    seconds = value / 1e9 if abs(value) > _NANOSECOND_DATES else float(value)
    return _APPLE_EPOCH + timedelta(seconds=seconds)


def to_apple_time(at: datetime) -> int:
    """``at`` as a Messages ``date`` (nanoseconds since 2001-01-01 UTC)."""
    return int((at - _APPLE_EPOCH).total_seconds() * 1e9)


def attributed_text(blob: bytes | None) -> str | None:
    """The plain text of a Messages ``attributedBody`` (an archived NSAttributedString),
    which newer macOS fills in place of ``text``: the bytes after the first
    ``NSString`` class name, behind a ``+`` and a length (one byte, or ``0x81`` and two
    bytes, or ``0x82`` and four bytes, little-endian). None when it cannot be read."""
    if not blob:
        return None
    start = blob.find(b"NSString")
    if start < 0:
        return None
    plus = blob.find(b"+", start + len(b"NSString"))
    if plus < 0 or plus - start > 24 or plus + 1 >= len(blob):
        return None
    pos = plus + 1
    length = blob[pos]
    pos += 1
    if length == 0x81:
        length = int.from_bytes(blob[pos : pos + 2], "little")
        pos += 2
    elif length == 0x82:
        length = int.from_bytes(blob[pos : pos + 4], "little")
        pos += 4
    if length <= 0 or pos + length > len(blob):
        return None
    return blob[pos : pos + length].decode("utf-8", errors="replace")


class MacMessagesReader:
    """Reads new texts from this Mac's Messages database (see the module docstring)."""

    def __init__(self, path: Path = DEFAULT_MESSAGES_DB) -> None:
        self._path = path

    @property
    def name(self) -> str:
        """For reports."""
        return "Messages on this Mac"

    @property
    def poll_seconds(self) -> float:
        """A local read is cheap: every few seconds."""
        return 3.0

    def _rows(self, since: int) -> list[tuple[object, ...]]:
        uri = f"file:{pathname2url(str(self._path))}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as db:
            return list(db.execute(_QUERY, (since,)).fetchall())

    def _unavailable(self) -> TextsUnavailable:
        try:
            present = self._path.exists()
        except OSError:  # macOS refused even to look: no Full Disk Access
            present = True
        return TextsUnavailable(_NO_ACCESS if present else _NO_DATABASE)

    def _read(self, since: datetime) -> list[TextMessage]:
        try:
            rows = self._rows(to_apple_time(since))
        except (sqlite3.Error, OSError):
            raise self._unavailable() from None
        texts: list[TextMessage] = []
        for date, text, body, sender in rows:
            content = text if isinstance(text, str) and text else None
            if content is None and isinstance(body, bytes):
                content = attributed_text(body)
            if content and isinstance(date, int):
                texts.append(TextMessage(apple_time(date), content, str(sender or "")))
        return texts

    async def texts_since(self, since: datetime) -> list[TextMessage]:
        """Texts received at or after ``since`` (newest 25)."""
        return await asyncio.to_thread(self._read, since)

    def check(self) -> str | None:
        """None when Messages can be read here, else why not (for the settings page).
        Run it in the process that runs the engine: Full Disk Access is per app."""
        try:
            self._rows(to_apple_time(datetime.now(UTC)))
        except (sqlite3.Error, OSError):
            return self._unavailable().detail
        return None
