"""File-backed resume provenance (C10, ADR-0009 §4, PV4).

Layout, per member (``member_id`` and ``opportunity_id`` are validated identifiers,
so they cannot climb out of the member directory)::

    <data_root>/<member>/provenance/<opportunity>.json   the latest Provenance
    <data_root>/<member>/jd/<sha256>.txt                 the JD snapshot, by hash

Writes are atomic (temp file + replace), so a crash never leaves half a record.
"""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
from pathlib import Path

from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.contracts.resume import Provenance

__all__ = ["FileProvenanceStore", "safe_path_part"]

_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]*$")


def safe_path_part(part: str) -> str:
    """``part`` as one file-name component; raises ``ValueError`` for anything that could
    leave its directory."""
    if not _SAFE.fullmatch(part) or part in {".", ".."}:
        msg = f"unsafe path component {part!r}"
        raise ValueError(msg)
    return part.replace(":", "_")


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=path.suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class FileProvenanceStore:
    """A :class:`~snoozehire.spine.services.ProvenanceStore` on the member's volume."""

    def __init__(self, data_root: Path) -> None:
        self._root = data_root

    def _member_dir(self, member_id: MemberId) -> Path:
        return self._root / safe_path_part(member_id)

    def _record_path(self, member_id: MemberId, opportunity_id: OpportunityId) -> Path:
        return self._member_dir(member_id) / "provenance" / f"{safe_path_part(opportunity_id)}.json"

    async def save(self, provenance: Provenance, jd_text: str) -> Provenance:
        """Store the record and the JD snapshot; returns the record with ``jd_path``."""
        return await asyncio.to_thread(self._save, provenance, jd_text)

    def _save(self, provenance: Provenance, jd_text: str) -> Provenance:
        member = self._member_dir(provenance.member_id)
        jd_path = member / "jd" / f"{provenance.jd_sha256}.txt"
        if not jd_path.exists():
            _write_atomic(jd_path, jd_text)
        stored = provenance.model_copy(update={"jd_path": str(jd_path)})
        path = self._record_path(provenance.member_id, provenance.opportunity_id)
        _write_atomic(path, stored.model_dump_json(indent=2))
        return stored

    async def get(self, member_id: MemberId, opportunity_id: OpportunityId) -> Provenance | None:
        """Return the stored record, or None."""
        return await asyncio.to_thread(self._get, member_id, opportunity_id)

    def _get(self, member_id: MemberId, opportunity_id: OpportunityId) -> Provenance | None:
        path = self._record_path(member_id, opportunity_id)
        if not path.is_file():
            return None
        return Provenance.model_validate_json(path.read_text(encoding="utf-8"))
