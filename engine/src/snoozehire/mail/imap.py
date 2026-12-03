"""A small, read-only IMAP client over the standard library (M1, M4, ADR-0006).

The client only ever emits a narrow, fixed command set:

* ``LOGIN`` with the app password (never logged),
* ``EXAMINE`` (read-only select, so nothing can be marked read or changed),
* ``UID SEARCH`` with ``SINCE``/``BEFORE``/``FROM``/``SUBJECT``/``HEADER``/``OR``,
* ``UID FETCH`` with ``(UID INTERNALDATE BODY.PEEK[HEADER])`` or ``(UID INTERNALDATE
  BODY.PEEK[])``: ``BODY.PEEK`` never sets ``\\Seen`` (M4),
* ``LOGOUT``.

It is synchronous (``imaplib``); the connector runs it in a worker thread.
"""

from __future__ import annotations

import contextlib
import imaplib
import re
import socket
import ssl
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from types import TracebackType
from typing import Any, Self, cast

from pydantic import SecretStr

from snoozehire.contracts.errors import ServiceUnreachable, SnoozeHireError

from .settings import MailServerSettings, TransportSecurity

__all__ = [
    "FetchedMessage",
    "ImapSession",
    "MailTransportError",
    "SearchTerm",
    "any_of",
    "imap_date",
    "quote",
]

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_FETCH_CHUNK = 200
_UID = re.compile(rb"\bUID (\d+)")
_INTERNALDATE = re.compile(
    rb'INTERNALDATE "\s?(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})"'
)


class MailTransportError(SnoozeHireError):
    """IMAP or SMTP failed (connect, login, protocol). Never carries a secret (SEC1)."""

    code = "mail_transport"


class MailUnreachable(MailTransportError, ServiceUnreachable):
    """The mail server could not be reached at all (DNS or network down): nothing was
    read or sent; a scheduled check skips this time (seen live: a third of the mail
    checks "failed" while the laptop was offline)."""

    code = "mail_unreachable"


def imap_date(day: date) -> str:
    """Format a date as IMAP ``dd-Mon-yyyy`` independent of the locale."""
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year:04d}"


def quote(value: str) -> str:
    """Quote an IMAP string. Control characters and non-ASCII are dropped, so a search
    term can never smuggle a second command (S3)."""
    clean = "".join(ch for ch in value if 32 <= ord(ch) < 127)
    return '"' + clean.replace("\\", "\\\\").replace('"', '\\"') + '"'


type SearchTerm = str
"""One IMAP search key, e.g. ``FROM "example.com"``."""


def any_of(terms: Sequence[SearchTerm]) -> SearchTerm:
    """Combine terms with nested binary ``OR`` (IMAP's only disjunction)."""
    if not terms:
        msg = "any_of() needs at least one term"
        raise ValueError(msg)
    expr = terms[0]
    for term in terms[1:]:
        expr = f"OR {expr} {term}"
    return expr


@dataclass(frozen=True, slots=True)
class FetchedMessage:
    """One message returned by ``UID FETCH``."""

    uid: int
    internal_date: datetime | None
    raw: bytes


def _parse_internaldate(meta: bytes) -> datetime | None:
    match = _INTERNALDATE.search(meta)
    if match is None:
        return None
    day, mon, year, hh, mm, ss, sign, oh, om = (g.decode() for g in match.groups())
    try:
        month = _MONTHS.index(mon.capitalize()) + 1
    except ValueError:
        return None
    offset = timedelta(hours=int(oh), minutes=int(om)) * (-1 if sign == "-" else 1)
    local = datetime(int(year), month, int(day), int(hh), int(mm), int(ss), tzinfo=timezone(offset))
    return local.astimezone(UTC)


def _parse_fetch(data: Sequence[object]) -> list[FetchedMessage]:
    """Parse imaplib FETCH data: tuples ``(meta, literal)`` followed by closing bytes.

    UID and INTERNALDATE may come before or after the literal, so trailing bytes are
    attached to the preceding message.
    """
    out: list[FetchedMessage] = []
    meta = b""
    literal: bytes | None = None

    def flush() -> None:
        uid_match = _UID.search(meta)
        if literal is not None and uid_match is not None:
            out.append(FetchedMessage(int(uid_match.group(1)), _parse_internaldate(meta), literal))

    for item in data:
        if isinstance(item, tuple):
            flush()
            pair = cast("tuple[bytes, bytes]", item)
            meta, literal = pair[0], pair[1]
        elif isinstance(item, bytes):
            meta += b" " + item
    flush()
    return out


def _chunks(values: Sequence[int], size: int) -> Iterator[Sequence[int]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


class ImapSession:
    """One read-only IMAP session. Use as a context manager::

    with ImapSession(settings, password) as imap:
        imap.examine("INBOX")
        uids = imap.search([f"SINCE {imap_date(day)}"])
    """

    def __init__(self, settings: MailServerSettings, password: SecretStr) -> None:
        self._settings = settings
        self._password = password
        self._conn: imaplib.IMAP4 | None = None

    def __enter__(self) -> Self:
        self.open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _connect(self) -> imaplib.IMAP4:
        s = self._settings
        if s.imap_security is TransportSecurity.TLS:
            context = ssl.create_default_context()
            return imaplib.IMAP4_SSL(
                s.imap_host, s.imap_port, ssl_context=context, timeout=s.timeout_seconds
            )
        conn = imaplib.IMAP4(s.imap_host, s.imap_port, timeout=s.timeout_seconds)
        if s.imap_security is TransportSecurity.STARTTLS:
            conn.starttls(ssl_context=ssl.create_default_context())
        return conn

    def open(self) -> None:
        """Connect and log in with the app password."""
        try:
            conn = self._connect()
        except (socket.gaierror, ConnectionError, TimeoutError) as exc:
            msg = f"imap connect to {self._settings.imap_host} failed: {type(exc).__name__}"
            raise MailUnreachable(msg) from None
        except (OSError, imaplib.IMAP4.error) as exc:
            msg = f"imap connect to {self._settings.imap_host} failed: {type(exc).__name__}"
            raise MailTransportError(msg) from None
        try:
            conn.login(str(self._settings.address), self._password.get_secret_value())
        except (OSError, imaplib.IMAP4.error):
            _safe_logout(conn)
            msg = "imap login failed (check the app password and that IMAP is enabled)"
            raise MailTransportError(msg) from None
        self._conn = conn

    def close(self) -> None:
        """Log out; never raises."""
        if self._conn is not None:
            _safe_logout(self._conn)
            self._conn = None

    @property
    def _c(self) -> imaplib.IMAP4:
        if self._conn is None:
            msg = "imap session is not open"
            raise MailTransportError(msg)
        return self._conn

    def examine(self, folder: str) -> int:
        """Open ``folder`` read-only (``EXAMINE``); return the message count."""
        try:
            typ, data = self._c.select(quote(folder), readonly=True)
        except (OSError, imaplib.IMAP4.error) as exc:
            msg = f"imap examine failed: {type(exc).__name__}"
            raise MailTransportError(msg) from None
        if typ != "OK":
            msg = f"imap folder {folder!r} cannot be opened"
            raise MailTransportError(msg)
        first = cast("list[Any]", data)[0] if data else b"0"
        return int(first) if isinstance(first, bytes) and first.isdigit() else 0

    def search(self, terms: Sequence[SearchTerm]) -> list[int]:
        """``UID SEARCH`` with ``terms`` ANDed; returns UIDs in ascending order."""
        if not terms:
            terms = ["ALL"]
        try:
            typ, data = self._c.uid("SEARCH", *terms)
        except (OSError, imaplib.IMAP4.error) as exc:
            msg = f"imap search failed: {type(exc).__name__}"
            raise MailTransportError(msg) from None
        if typ != "OK":
            msg = "imap search was refused"
            raise MailTransportError(msg)
        uids: list[int] = []
        for item in data:
            if isinstance(item, bytes):
                uids.extend(int(tok) for tok in item.split() if tok.isdigit())
        return sorted(set(uids))

    def _fetch(self, uids: Sequence[int], section: str) -> list[FetchedMessage]:
        out: list[FetchedMessage] = []
        for chunk in _chunks(list(uids), _FETCH_CHUNK):
            uid_set = ",".join(str(u) for u in chunk)
            try:
                typ, data = self._c.uid(
                    "FETCH", uid_set, f"(UID INTERNALDATE BODY.PEEK[{section}])"
                )
            except (OSError, imaplib.IMAP4.error) as exc:
                msg = f"imap fetch failed: {type(exc).__name__}"
                raise MailTransportError(msg) from None
            if typ != "OK":
                msg = "imap fetch was refused"
                raise MailTransportError(msg)
            out.extend(_parse_fetch(cast("list[object]", data)))
        return out

    def fetch_headers(self, uids: Sequence[int]) -> list[FetchedMessage]:
        """Headers only, with ``BODY.PEEK[HEADER]`` (does not mark read, M4)."""
        return self._fetch(uids, "HEADER")

    def fetch_full(self, uids: Sequence[int]) -> list[FetchedMessage]:
        """Whole messages, with ``BODY.PEEK[]`` (does not mark read, M4)."""
        return self._fetch(uids, "")


def _safe_logout(conn: imaplib.IMAP4) -> None:
    try:
        conn.logout()
    except (OSError, imaplib.IMAP4.error):
        with contextlib.suppress(OSError):
            conn.shutdown()
