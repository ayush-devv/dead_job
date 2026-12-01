"""Evidence capture and retention (BF3, PV6, C10, SEC1).

Per application the engine keeps a screenshot, the saved page and a step trace, with
secrets masked. Dry runs keep the same evidence. Files live under
``<root>/<member>/<opportunity>/`` and are referenced by SHA-256 (ADR-0009).

Retention (PV6): saved pages are gzip-compressed, screenshots are kept, and step traces
expire after ``trace_retention_days`` (:func:`prune_evidence`).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from snoozehire.contracts.tools import EvidenceKind, EvidenceRef

__all__ = [
    "MASK",
    "EvidenceStore",
    "TraceEntry",
    "mask_secrets",
    "prune_evidence",
    "safe_segment",
]

MASK = "•••masked•••"
"""What a secret is replaced with in every stored file."""

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_PASSWORD_VALUE = re.compile(
    r"(<input\b[^>]*\btype\s*=\s*[\"']?password[\"']?[^>]*\bvalue\s*=\s*)([\"'])(.*?)\2",
    re.IGNORECASE | re.DOTALL,
)
_PASSWORD_VALUE_FIRST = re.compile(
    r"(<input\b[^>]*\bvalue\s*=\s*)([\"'])(.*?)\2([^>]*\btype\s*=\s*[\"']?password)",
    re.IGNORECASE | re.DOTALL,
)
_TRACE_SUFFIX = ".trace.jsonl"


def safe_segment(text: str, *, limit: int = 64) -> str:
    """Make ``text`` safe as one path segment on every OS (no ``:``, ``/`` or ``..``)."""
    cleaned = _UNSAFE.sub("_", text).strip("._") or "x"
    return cleaned[:limit]


def mask_secrets(text: str, secrets: Iterable[str]) -> str:
    """Replace every known secret value and every password ``value=`` attribute."""
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(secret, MASK)
    text = _PASSWORD_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}{m.group(2)}", text)
    return _PASSWORD_VALUE_FIRST.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{MASK}{m.group(2)}{m.group(4)}", text
    )


@dataclass(slots=True)
class TraceEntry:
    """One step of the masked action trace (BF3, X6). Typed values are never stored."""

    at: str
    action: str
    target: str = ""
    selector: str = ""
    label: str = ""
    value_hint: str = ""
    url: str = ""
    outcome: str = "ok"
    detail: str = ""
    extra: dict[str, str] = field(default_factory=dict[str, str])


class EvidenceStore:
    """Writes evidence files for one member and opportunity and returns their refs."""

    def __init__(
        self,
        root: Path,
        member_id: str,
        opportunity_id: str,
        *,
        compress_pages: bool = True,
        clock: Callable[[], datetime],
    ) -> None:
        self._dir = root / safe_segment(member_id) / safe_segment(opportunity_id)
        self._compress = compress_pages
        self._clock = clock
        self._seq = 0
        self.refs: list[EvidenceRef] = []

    @property
    def directory(self) -> Path:
        """The evidence directory of this opportunity."""
        return self._dir

    def _path(self, label: str, suffix: str) -> Path:
        self._dir.mkdir(parents=True, exist_ok=True)
        self._seq += 1
        stamp = self._clock().strftime("%Y%m%dT%H%M%S")
        return self._dir / f"{stamp}-{self._seq:03d}-{safe_segment(label, limit=40)}{suffix}"

    def _record(self, kind: EvidenceKind, path: Path, data: bytes, label: str) -> EvidenceRef:
        path.write_bytes(data)
        ref = EvidenceRef(
            kind=kind,
            path=str(path),
            sha256=hashlib.sha256(data).hexdigest(),
            label=label,
            masked=True,
            captured_at=self._clock(),
        )
        self.refs.append(ref)
        return ref

    def write_screenshot(self, png: bytes, label: str) -> EvidenceRef:
        """Store a (masked) screenshot."""
        return self._record(EvidenceKind.SCREENSHOT, self._path(label, ".png"), png, label)

    def write_page(self, html: str, label: str, secrets: Iterable[str] = ()) -> EvidenceRef:
        """Store the page HTML with secrets masked, gzip-compressed by default (PV6)."""
        data = mask_secrets(html, secrets).encode("utf-8")
        if self._compress:
            return self._record(
                EvidenceKind.PAGE_HTML,
                self._path(label, ".html.gz"),
                gzip.compress(data, mtime=0),
                label,
            )
        return self._record(EvidenceKind.PAGE_HTML, self._path(label, ".html"), data, label)

    def write_trace(
        self, entries: Sequence[TraceEntry], label: str, secrets: Iterable[str] = ()
    ) -> EvidenceRef:
        """Store the step trace as JSON lines with secrets masked."""
        secret_list = list(secrets)
        lines = [
            mask_secrets(json.dumps(asdict(e), ensure_ascii=False), secret_list) for e in entries
        ]
        data = ("\n".join(lines) + "\n").encode("utf-8") if lines else b""
        return self._record(EvidenceKind.STEP_TRACE, self._path(label, _TRACE_SUFFIX), data, label)

    def write_confirmation(
        self, *, url: str, text: str | None, label: str, secrets: Iterable[str] = ()
    ) -> EvidenceRef:
        """Store the detected BF2 confirmation (URL and excerpt)."""
        payload = json.dumps({"url": url, "text": text or ""}, ensure_ascii=False)
        data = mask_secrets(payload, secrets).encode("utf-8")
        return self._record(
            EvidenceKind.CONFIRMATION, self._path(label, ".confirmation.json"), data, label
        )


DIAGNOSTIC_LABELS = ("end-of-run", "parked-")
"""Labels of the evidence kept when a run ends without a submit (BF3): screenshots and
pages of a partly filled form, kept to diagnose it, never as proof of an application."""


def prune_evidence(root: Path, *, trace_retention_days: int, now: datetime) -> list[Path]:
    """Delete step traces, and the screenshots and pages of runs that ended without a
    submit (:data:`DIAGNOSTIC_LABELS`), older than the retention period (PV6). Proof of
    an application (confirmations, the pre-submit page and screenshot) stays.

    Returns the deleted paths. Ages come from file modification times.
    """
    if not root.exists():
        return []
    cutoff = (now - timedelta(days=trace_retention_days)).timestamp()
    removed: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        diagnostic = any(f"-{label}" in path.name for label in DIAGNOSTIC_LABELS)
        if not (path.name.endswith(_TRACE_SUFFIX) or diagnostic):
            continue
        if path.stat().st_mtime < cutoff:
            path.unlink()
            removed.append(path)
    return removed
