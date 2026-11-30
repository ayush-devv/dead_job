"""A member's files on disk, for export and erasure (PV4, TM2, ADR-0009 section 4).

Modules spell a member's directory in a few ways (the raw ID, ``member_slug``,
``safe_path_part`` and ``safe_segment``); for a plain ID like ``asha`` they agree, for
one like ``asha@example.com`` they do not. :func:`locate_member_files` gathers every
spelling, so nothing of the member is left behind:

* **data** (exported and deleted): ``members/<id>/`` (profile, fact bank, Q&A bank,
  imported and tailored resumes, provenance, JD snapshots, attempts, proposals, the
  sent log), ``evidence/<id>/`` (screenshots, saved pages, traces) and, on a laptop,
  the member's ``config.yaml``;
* **private** (deleted, never exported): the browser profile ``browser/<id>/`` (cookies
  and the LinkedIn session) and the Claude Code run directories ``runs/<id>/``.

On the team server the member's ``config.yaml`` is kept: the admin's
``snoozehire server member remove --purge`` removes it with the member's worker.
A directory that another known member's ID also maps to is never touched (it is
listed in :attr:`MemberFiles.shared`), and nothing outside the data directory (or the
runs directory) ever is. Symbolic links are removed, never followed.
"""

from __future__ import annotations

import contextlib
import shutil
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from snoozehire.browser.evidence import safe_segment
from snoozehire.config.paths import CONFIG_FILE, member_slug
from snoozehire.contracts.config import RunMode
from snoozehire.spine.provenance import safe_path_part

__all__ = [
    "MemberFiles",
    "delete_member_files",
    "export_member_files",
    "locate_member_files",
    "member_spellings",
]


@dataclass(slots=True)
class MemberFiles:
    """Where one member's files are (see the module docstring)."""

    data_dir: Path
    data: list[Path] = field(default_factory=list[Path])
    private: list[Path] = field(default_factory=list[Path])
    kept: list[Path] = field(default_factory=list[Path])
    """Member files deliberately left in place (the server config)."""
    shared: list[Path] = field(default_factory=list[Path])
    """Paths another known member's ID also maps to: never touched."""

    def existing(self) -> list[Path]:
        """Every data and private path that exists now."""
        return [p for p in (*self.data, *self.private) if p.exists() or p.is_symlink()]


def member_spellings(member_id: str) -> set[str]:
    """Every directory name a module may use for ``member_id``."""
    names = {member_id, member_slug(member_id), safe_segment(member_id)}
    with contextlib.suppress(ValueError):
        names.add(safe_path_part(member_id))
    return {n for n in names if n not in {"", ".", ".."} and "/" not in n and "\\" not in n}


def _inside(path: Path, root: Path) -> bool:
    """True when ``path`` (not followed if it is a link) is strictly inside ``root``."""
    try:
        parent = path.parent.resolve()
        base = root.resolve()
    except OSError:
        return False
    return parent == base or base in parent.parents


def _candidates(data_dir: Path, runs_dir: Path, member_id: str) -> dict[str, list[Path]]:
    """Candidate paths of ``member_id`` per kind: ``data``, ``browser`` and ``runs``."""
    names = sorted(member_spellings(member_id))
    return {
        "data": [data_dir / "members" / n for n in names]
        + [data_dir / "evidence" / n for n in names],
        "browser": [data_dir / "browser" / n for n in names],
        "runs": [runs_dir / n for n in names],
    }


def locate_member_files(
    data_dir: Path,
    member_id: str,
    *,
    mode: RunMode,
    runs_dir: Path | None = None,
    other_members: Iterable[str] = (),
    owns_config: bool = True,
) -> MemberFiles:
    """Every file location of ``member_id`` under ``data_dir`` (see the module docstring).

    ``runs_dir`` is where Claude Code run directories live (``$SNOOZEHIRE_RUNS_DIR``,
    default ``<data_dir>/runs``). ``other_members`` are the other member IDs the
    installation knows: a path one of them also maps to is left alone. On a laptop,
    ``owns_config`` False (the settings file names another member, or does not load)
    keeps ``config.yaml`` out of the export and the deletion."""
    runs = runs_dir if runs_dir is not None else data_dir / "runs"
    mine = _candidates(data_dir, runs, member_id)
    taken: set[Path] = set()
    for other in set(other_members) - {member_id}:
        for paths in _candidates(data_dir, runs, other).values():
            taken.update(paths)
    found = MemberFiles(data_dir=data_dir)
    for target, paths, root in (
        (found.data, mine["data"], data_dir),
        (found.private, mine["browser"], data_dir),
        (found.private, mine["runs"], runs),
    ):
        for path in paths:
            if path in taken:
                found.shared.append(path)
            elif _inside(path, root) and path not in target:
                target.append(path)
    if mode is RunMode.LAPTOP:
        (found.data if owns_config else found.kept).append(data_dir / CONFIG_FILE)
    else:
        found.kept.extend(
            p / CONFIG_FILE for p in found.data if p.parent.name == "members" and p.is_dir()
        )
    return found


def _files(root: Path, base: Path) -> Iterator[Path]:
    """Regular files under ``root`` (itself a file or a directory), never following a
    symbolic link and never leaving ``base``."""
    if root.is_symlink() or not root.exists():
        return
    if root.is_file():
        if _inside(root, base):
            yield root
        return
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        if any((root / parent).is_symlink() for parent in path.relative_to(root).parents):
            continue
        if _inside(path, base):
            yield path


def export_member_files(files: MemberFiles, archive: zipfile.ZipFile) -> int:
    """Add the member's data files to ``archive`` under ``files/<path in the data
    directory>``; returns the number of files. The browser profile and run directories
    are not exported (cookies, session tokens)."""
    count = 0
    base = files.data_dir
    for root in files.data:
        for path in _files(root, base):
            arcname = "files/" + path.relative_to(base).as_posix()
            archive.write(path, arcname)
            count += 1
    return count


def _remove(path: Path) -> bool:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
        return True
    if path.is_dir():
        shutil.rmtree(path)
        return True
    return False


def delete_member_files(files: MemberFiles) -> list[Path]:
    """Delete the member's data and private files; returns what was removed. The
    files in :attr:`MemberFiles.kept` stay (the server config)."""
    removed: list[Path] = []
    for root in (*files.data, *files.private):
        keep = [k for k in files.kept if k.parent == root and k.is_file()]
        if keep and root.is_dir() and not root.is_symlink():
            for child in sorted(root.iterdir()):
                if child not in keep and _remove(child):
                    removed.append(child)
            continue
        if _remove(root):
            removed.append(root)
    return removed
