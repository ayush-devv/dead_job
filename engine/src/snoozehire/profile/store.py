"""Versioned, member-scoped storage for fact banks and profiles (ON2, ON11, TM2, C10).

Every save creates a new version (``latest + 1``); old versions are kept so provenance
can always say which fact bank an application used (C10). Two implementations of
:class:`~snoozehire.contracts.resume.FactBankProvider`:

* :class:`FileFactBankProvider` writes JSON files under the member's own directory
  (``<root>/<member_id>/fact_bank/v0001.json``), atomically and under a file lock;
* :class:`InMemoryFactBankProvider` for tests and single-process use.

The same pattern stores :class:`~snoozehire.contracts.resume.Profile` versions
(:class:`FileProfileStore`, :class:`InMemoryProfileStore`). Member IDs are validated
before they become paths, so an ID can never escape the data directory (S3, TM2).
The core module's database store can replace these behind the same protocol.
"""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
from collections.abc import Iterable
from pathlib import Path

from filelock import FileLock
from pydantic import BaseModel

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.errors import MemberScopeViolation, NotFound
from snoozehire.contracts.resume import FactBank, FactBankItem, Profile

__all__ = [
    "FileFactBankProvider",
    "FileProfileStore",
    "InMemoryFactBankProvider",
    "InMemoryProfileStore",
    "VersionedJsonStore",
    "atomic_write",
    "member_dir",
    "updated_fact",
    "with_fact",
    "without_fact",
]

_MEMBER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,127}$")
_VERSION_FILE = re.compile(r"^v(\d{4,})\.json$")


def member_dir(root: Path, member_id: str) -> Path:
    """``root/<member_id>``, refusing IDs that are not plain names (no ``..``, ``/``, ``:``)."""
    if not _MEMBER.fullmatch(member_id) or member_id in {".", ".."} or ".." in member_id:
        msg = f"invalid member id {member_id!r}"
        raise MemberScopeViolation(msg)
    base = root.resolve()
    path = (base / member_id).resolve()
    if path.parent != base:
        msg = "member directory escapes the data root"
        raise MemberScopeViolation(msg)
    return path


def atomic_write(path: Path, data: str) -> None:
    """Write ``data`` to ``path`` atomically (temp file + replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class VersionedJsonStore[M: BaseModel]:
    """Versioned JSON documents of one kind, one directory per member."""

    def __init__(self, root: Path, kind: str, model: type[M]) -> None:
        self.root = root
        self.kind = kind
        self.model = model

    def _dir(self, member_id: str) -> Path:
        return member_dir(self.root, member_id) / self.kind

    def versions(self, member_id: str) -> list[int]:
        """Stored version numbers, ascending."""
        folder = self._dir(member_id)
        if not folder.is_dir():
            return []
        found = (_VERSION_FILE.fullmatch(p.name) for p in folder.iterdir())
        return sorted(int(m.group(1)) for m in found if m)

    def load(self, member_id: str, version: int) -> M | None:
        """One version, or None."""
        path = self._dir(member_id) / f"v{version:04d}.json"
        if not path.is_file():
            return None
        return self.model.model_validate_json(path.read_text("utf-8"))

    def latest(self, member_id: str) -> M | None:
        """The newest version, or None."""
        versions = self.versions(member_id)
        return self.load(member_id, versions[-1]) if versions else None

    def save_next(self, member_id: str, document: M, *, version_field: str = "version") -> M:
        """Store ``document`` as ``latest + 1`` and return it with that version."""
        folder = self._dir(member_id)
        folder.mkdir(parents=True, exist_ok=True)
        with FileLock(str(folder / ".lock"), timeout=30):
            versions = self.versions(member_id)
            number = (versions[-1] if versions else 0) + 1
            stored = document.model_copy(update={version_field: number})
            stored = self.model.model_validate(stored.model_dump())
            atomic_write(folder / f"v{number:04d}.json", stored.model_dump_json(indent=2))
        return stored


class FileFactBankProvider:
    """File-backed :class:`~snoozehire.contracts.resume.FactBankProvider` (ON11)."""

    def __init__(self, root: Path) -> None:
        self._store = VersionedJsonStore(root, "fact_bank", FactBank)

    async def latest(self, member_id: str) -> FactBank | None:
        """The newest fact bank of ``member_id``."""
        return await asyncio.to_thread(self._store.latest, member_id)

    async def get(self, member_id: str, version: int) -> FactBank | None:
        """One version (C10 provenance)."""
        return await asyncio.to_thread(self._store.load, member_id, version)

    async def save(self, fact_bank: FactBank) -> FactBank:
        """Store a new version; the stored copy carries its assigned version."""
        stamped = fact_bank.model_copy(update={"created_at": utc_now()})
        return await asyncio.to_thread(self._store.save_next, fact_bank.member_id, stamped)


class InMemoryFactBankProvider:
    """In-memory :class:`~snoozehire.contracts.resume.FactBankProvider`."""

    def __init__(self) -> None:
        self._banks: dict[str, list[FactBank]] = {}

    async def latest(self, member_id: str) -> FactBank | None:
        """The newest fact bank of ``member_id``."""
        banks = self._banks.get(member_id)
        return banks[-1] if banks else None

    async def get(self, member_id: str, version: int) -> FactBank | None:
        """One version."""
        return next((b for b in self._banks.get(member_id, []) if b.version == version), None)

    async def save(self, fact_bank: FactBank) -> FactBank:
        """Store a new version."""
        banks = self._banks.setdefault(fact_bank.member_id, [])
        stored = fact_bank.model_copy(update={"version": len(banks) + 1, "created_at": utc_now()})
        banks.append(stored)
        return stored


class FileProfileStore:
    """Versioned profiles on disk (ON3, ON11)."""

    def __init__(self, root: Path) -> None:
        self._store = VersionedJsonStore(root, "profile", Profile)

    async def latest(self, member_id: str) -> Profile | None:
        """The current profile."""
        return await asyncio.to_thread(self._store.latest, member_id)

    async def get(self, member_id: str, version: int) -> Profile | None:
        """One version."""
        return await asyncio.to_thread(self._store.load, member_id, version)

    async def save(self, profile: Profile) -> Profile:
        """Store a new version with a fresh ``updated_at``."""
        stamped = profile.model_copy(update={"updated_at": utc_now()})
        return await asyncio.to_thread(self._store.save_next, profile.member_id, stamped)


class InMemoryProfileStore:
    """In-memory versioned profiles."""

    def __init__(self) -> None:
        self._profiles: dict[str, list[Profile]] = {}

    async def latest(self, member_id: str) -> Profile | None:
        """The current profile."""
        profiles = self._profiles.get(member_id)
        return profiles[-1] if profiles else None

    async def get(self, member_id: str, version: int) -> Profile | None:
        """One version."""
        return next((p for p in self._profiles.get(member_id, []) if p.version == version), None)

    async def save(self, profile: Profile) -> Profile:
        """Store a new version."""
        profiles = self._profiles.setdefault(profile.member_id, [])
        stored = profile.model_copy(update={"version": len(profiles) + 1, "updated_at": utc_now()})
        profiles.append(stored)
        return stored


# --------------------------------------------------------------------------- edits (ON11)


def with_fact(bank: FactBank, item: FactBankItem) -> FactBank:
    """``bank`` plus ``item`` (save it to get a new version)."""
    if item.parent_id is not None and bank.get(item.parent_id) is None:
        msg = f"parent fact {item.parent_id!r} does not exist"
        raise NotFound(msg)
    return FactBank(
        member_id=bank.member_id,
        version=bank.version,
        items=[*bank.items, item],
        created_at=bank.created_at,
    )


def updated_fact(bank: FactBank, fact_id: str, **changes: object) -> FactBank:
    """``bank`` with one fact changed (its ID stays)."""
    if "id" in changes:
        msg = "a fact's id cannot change; remove it and add a new one"
        raise ValueError(msg)
    items: list[FactBankItem] = []
    found = False
    for item in bank.items:
        if item.id == fact_id:
            found = True
            item = FactBankItem.model_validate({**item.model_dump(), **changes})
        items.append(item)
    if not found:
        msg = f"fact {fact_id!r} not found"
        raise NotFound(msg)
    return bank.model_copy(update={"items": items})


def without_fact(bank: FactBank, fact_id: str, *, cascade: bool = False) -> FactBank:
    """``bank`` without one fact; its children go too only with ``cascade``."""
    if bank.get(fact_id) is None:
        msg = f"fact {fact_id!r} not found"
        raise NotFound(msg)
    removed = {fact_id}
    children = [i.id for i in bank.items if i.parent_id == fact_id]
    if children and not cascade:
        msg = f"fact {fact_id!r} has {len(children)} child fact(s); pass cascade=True"
        raise ValueError(msg)
    changed = True
    while changed:
        changed = False
        for item in bank.items:
            if item.parent_id in removed and item.id not in removed:
                removed.add(item.id)
                changed = True
    keep: Iterable[FactBankItem] = (i for i in bank.items if i.id not in removed)
    return bank.model_copy(update={"items": list(keep)})
