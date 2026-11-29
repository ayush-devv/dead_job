"""A small fake IMAP4rev1 server for offline tests (X4, M4, BF4).

It speaks just enough IMAP for :mod:`snoozehire.mail.imap` and keeps evidence:

* :attr:`FakeImapServer.commands`: every command line (the LOGIN password masked),
* :attr:`FakeImapServer.sessions`: how many connections logged in,
* per-message ``flags`` (``\\Seen`` is set only by a non-PEEK fetch in a read-write
  ``SELECT``, exactly like a real server), so tests can prove nothing was marked read.

Runs in a background thread on ``127.0.0.1`` with an ephemeral port. Use it as a
context manager or call :meth:`start` / :meth:`stop`.
"""

from __future__ import annotations

import re
import socketserver
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from email import message_from_bytes, policy
from email.message import EmailMessage
from types import TracebackType
from typing import Self, cast

__all__ = ["FakeImapServer", "StoredMessage"]

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_TOKEN = re.compile(rb'"((?:[^"\\]|\\.)*)"|(\()|(\))|([^\s()"]+)')
_ITEM = re.compile(r"BODY(?:\.PEEK)?\[[^\]]*\]|[A-Z0-9.]+", re.IGNORECASE)

type _Pred = Callable[[StoredMessage], bool]


@dataclass
class StoredMessage:
    """One message in a fake folder."""

    uid: int
    raw: bytes
    internal_date: datetime
    flags: set[str] = field(default_factory=set[str])

    def parsed(self) -> EmailMessage:
        """The message parsed with the default policy."""
        return message_from_bytes(self.raw, policy=policy.default)

    def header(self, name: str) -> str:
        """A header value, or ``""``."""
        value = self.parsed().get(name)
        return str(value) if value is not None else ""

    def header_bytes(self) -> bytes:
        """The raw header block including the blank line."""
        end = self.raw.find(b"\r\n\r\n")
        sep = 4
        if end < 0:
            end, sep = self.raw.find(b"\n\n"), 2
        return self.raw if end < 0 else self.raw[: end + sep]


def _imap_internaldate(moment: datetime) -> str:
    m = moment.astimezone(UTC)
    return f'"{m.day:02d}-{_MONTHS[m.month - 1]}-{m.year} {m:%H:%M:%S} +0000"'


def _parse_date(token: str) -> date:
    day, mon, year = token.split("-")
    return date(int(year), _MONTHS.index(mon.capitalize()) + 1, int(day))


def _tokens(line: bytes) -> list[str]:
    out: list[str] = []
    for quoted, lpar, rpar, atom in _TOKEN.findall(line):
        if lpar or rpar:
            out.append((lpar or rpar).decode())
        elif atom:
            out.append(atom.decode())
        else:
            out.append(re.sub(rb"\\(.)", rb"\1", quoted).decode())
    return out


class _Search:
    """Evaluates IMAP search keys against one message."""

    def __init__(self, tokens: list[str]) -> None:
        self.tokens = tokens
        self.pos = 0

    def _next(self) -> str:
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def parse_all(self) -> list[_Pred]:
        preds: list[_Pred] = []
        while self.pos < len(self.tokens):
            preds.append(self.parse_key())
        return preds

    def parse_key(self) -> _Pred:
        key = self._next().upper()
        if key == "(":
            inner: list[_Pred] = []
            while self.tokens[self.pos] != ")":
                inner.append(self.parse_key())
            self.pos += 1
            return lambda m: all(p(m) for p in inner)
        if key == "OR":
            left, right = self.parse_key(), self.parse_key()
            return lambda m: left(m) or right(m)
        if key == "NOT":
            inner_pred = self.parse_key()
            return lambda m: not inner_pred(m)
        if key == "ALL":
            return lambda m: True
        if key in {"SEEN", "UNSEEN"}:
            want = key == "SEEN"
            return lambda m: ("\\Seen" in m.flags) == want
        if key in {"SINCE", "BEFORE", "ON"}:
            day = _parse_date(self._next())
            if key == "SINCE":
                return lambda m: m.internal_date.astimezone(UTC).date() >= day
            if key == "BEFORE":
                return lambda m: m.internal_date.astimezone(UTC).date() < day
            return lambda m: m.internal_date.astimezone(UTC).date() == day
        if key in {"FROM", "TO", "SUBJECT", "CC"}:
            needle = self._next().lower()
            name = key.capitalize()
            return lambda m: needle in m.header(name).lower()
        if key == "HEADER":
            name, needle = self._next(), self._next().lower()
            return lambda m: needle in m.header(name).lower()
        if key in {"TEXT", "BODY"}:
            text_needle = self._next().lower().encode()
            return lambda m: text_needle in m.raw.lower()
        msg = f"unsupported search key {key}"
        raise ValueError(msg)


def _uid_set(spec: str, folder: list[StoredMessage]) -> list[StoredMessage]:
    wanted: set[int] = set()
    top = max((m.uid for m in folder), default=0)
    for part in spec.split(","):
        if ":" in part:
            lo, hi = (top if x == "*" else int(x) for x in part.split(":"))
            wanted.update(range(min(lo, hi), max(lo, hi) + 1))
        else:
            wanted.add(top if part == "*" else int(part))
    return [m for m in folder if m.uid in wanted]


class _Handler(socketserver.StreamRequestHandler):
    timeout = 10

    @property
    def fake(self) -> FakeImapServer:
        """The fake that owns this connection."""
        return cast("_Server", self.server).fake

    def _send(self, data: bytes | str) -> None:
        self.wfile.write(data.encode() if isinstance(data, str) else data)

    def handle(self) -> None:
        fake = self.fake
        self.selected: str | None = None
        self.readonly = True
        self.authed = False
        self._send("* OK [CAPABILITY IMAP4rev1 AUTH=PLAIN] fake imap ready\r\n")
        while True:
            try:
                line = self.rfile.readline()
            except (TimeoutError, OSError):
                return
            if not line:
                return
            line = line.rstrip(b"\r\n")
            tag, _, rest = line.partition(b" ")
            fake.log(rest)
            try:
                if self._dispatch(tag.decode(), rest):
                    return
            except (ValueError, IndexError, KeyError) as exc:
                self._send(f"{tag.decode()} BAD {exc}\r\n")

    def _dispatch(self, tag: str, rest: bytes) -> bool:
        fake = self.fake
        tokens = _tokens(rest)
        cmd = tokens[0].upper() if tokens else ""
        if cmd == "CAPABILITY":
            self._send(f"* CAPABILITY IMAP4rev1 AUTH=PLAIN\r\n{tag} OK done\r\n")
        elif cmd == "NOOP":
            self._send(f"{tag} OK noop\r\n")
        elif cmd == "LOGOUT":
            self._send(f"* BYE bye\r\n{tag} OK logout\r\n")
            return True
        elif cmd == "LOGIN":
            if tokens[1] == fake.username and tokens[2] == fake.password:
                self.authed = True
                fake.note_login()
                self._send(f"{tag} OK [CAPABILITY IMAP4rev1] logged in\r\n")
            else:
                self._send(f"{tag} NO [AUTHENTICATIONFAILED] Invalid credentials\r\n")
        elif not self.authed:
            self._send(f"{tag} NO login first\r\n")
        elif cmd in {"SELECT", "EXAMINE"}:
            self._select(tag, tokens[1], readonly=cmd == "EXAMINE")
        elif cmd == "CLOSE":
            self.selected = None
            self._send(f"{tag} OK closed\r\n")
        elif cmd == "UID" and self.selected is not None:
            self._uid(tag, tokens[1].upper(), rest)
        else:
            self._send(f"{tag} BAD unsupported {cmd}\r\n")
        return False

    def _select(self, tag: str, name: str, *, readonly: bool) -> None:
        folder = self.fake.folder(name, create=False)
        if folder is None:
            self._send(f"{tag} NO no such folder\r\n")
            return
        self.selected, self.readonly = name, readonly
        top = max((m.uid for m in folder), default=0)
        access = "READ-ONLY" if readonly else "READ-WRITE"
        self._send(
            f"* {len(folder)} EXISTS\r\n* 0 RECENT\r\n* OK [UIDVALIDITY 1] ok\r\n"
            f"* OK [UIDNEXT {top + 1}] ok\r\n{tag} OK [{access}] selected\r\n"
        )

    def _uid(self, tag: str, sub: str, rest: bytes) -> None:
        folder = self.fake.folder(self.selected or "INBOX") or []
        args = rest.split(b" ", 2)[2] if rest.count(b" ") >= 2 else b""
        if sub == "SEARCH":
            preds = _Search(_tokens(args)).parse_all()
            uids = [str(m.uid) for m in folder if all(p(m) for p in preds)]
            self._send(
                f"* SEARCH {' '.join(uids)}\r\n{tag} OK search done\r\n".replace(" \r", "\r")
            )
        elif sub == "FETCH":
            spec, _, items_raw = args.decode().partition(" ")
            items = [i.upper() for i in _ITEM.findall(items_raw)]
            for seq, msg in enumerate(_uid_set(spec, folder), start=1):
                self._send(self._fetch_one(seq, msg, items))
            self._send(f"{tag} OK fetch done\r\n")
        else:
            self._send(f"{tag} BAD unsupported UID {sub}\r\n")

    def _fetch_one(self, seq: int, msg: StoredMessage, items: list[str]) -> bytes:
        parts: list[bytes] = [f"UID {msg.uid}".encode()]
        for item in items:
            if item == "UID":
                continue
            if item == "INTERNALDATE":
                parts.append(f"INTERNALDATE {_imap_internaldate(msg.internal_date)}".encode())
            elif item == "FLAGS":
                parts.append(f"FLAGS ({' '.join(sorted(msg.flags))})".encode())
            elif item.startswith("BODY") or item == "RFC822":
                section = item[item.find("[") + 1 : item.rfind("]")] if "[" in item else ""
                payload = msg.header_bytes() if section.startswith("HEADER") else msg.raw
                label = "RFC822" if item == "RFC822" else f"BODY[{section}]"
                parts.append(f"{label} {{{len(payload)}}}\r\n".encode() + payload)
                if not item.startswith("BODY.PEEK") and not self.readonly:
                    msg.flags.add("\\Seen")
        return f"* {seq} FETCH (".encode() + b" ".join(parts) + b")\r\n"


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, fake: FakeImapServer) -> None:
        self.fake = fake
        super().__init__(("127.0.0.1", 0), _Handler)


class FakeImapServer:
    """An in-process fake IMAP server with folders, flags and a command log."""

    def __init__(
        self,
        *,
        username: str = "asha.test@example.com",
        password: str = "fake-app-password",  # noqa: S107 - test value
    ) -> None:
        self.username = username
        self.password = password
        self.folders: dict[str, list[StoredMessage]] = {"INBOX": [], "[Gmail]/Sent Mail": []}
        self.commands: list[str] = []
        self.sessions = 0
        self._next_uid = 1
        self._lock = threading.Lock()
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    # -------------------------------------------------------------- state

    def log(self, line: bytes) -> None:
        """Record a command line, masking the LOGIN password."""
        text = line.decode("utf-8", "replace")
        if text.upper().startswith("LOGIN "):
            text = " ".join(text.split(" ")[:2]) + " ***"
        with self._lock:
            self.commands.append(text)

    def note_login(self) -> None:
        """Count one logged-in session."""
        with self._lock:
            self.sessions += 1

    def folder(self, name: str, *, create: bool = True) -> list[StoredMessage] | None:
        """The messages of folder ``name``."""
        with self._lock:
            if name not in self.folders and create:
                self.folders[name] = []
            return self.folders.get(name)

    def add(
        self,
        raw: bytes | EmailMessage,
        *,
        folder: str = "INBOX",
        internal_date: datetime | None = None,
        flags: set[str] | None = None,
    ) -> StoredMessage:
        """Deliver one message; returns it (with its UID)."""
        data = raw.as_bytes() if isinstance(raw, EmailMessage) else raw
        when = internal_date or datetime.now(UTC)
        box = self.folder(folder)
        assert box is not None
        with self._lock:
            stored = StoredMessage(self._next_uid, data, when, set(flags or set()))
            self._next_uid += 1
            box.append(stored)
        return stored

    def commands_matching(self, pattern: str) -> list[str]:
        """Logged commands matching the regular expression ``pattern``."""
        rx = re.compile(pattern, re.IGNORECASE)
        return [c for c in self.commands if rx.search(c)]

    # -------------------------------------------------------------- lifecycle

    @property
    def host(self) -> str:
        """Always ``127.0.0.1``."""
        return "127.0.0.1"

    @property
    def port(self) -> int:
        """The bound port (after :meth:`start`)."""
        if self._server is None:
            msg = "server not started"
            raise RuntimeError(msg)
        return int(self._server.server_address[1])

    def start(self) -> Self:
        """Start serving in a background thread."""
        self._server = _Server(self)
        self._thread = threading.Thread(
            target=self._server.serve_forever, args=(0.05,), daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        """Stop serving and close every socket."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()
