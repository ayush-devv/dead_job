"""The installed engine's version: changes whenever the engine's code changes.

The package version alone stays the same between development installs (an editable
install keeps ``0.1.0`` across commits) and a git commit misses uncommitted edits, so
the version is the package version plus a short hash of every source file the engine
runs (``*.py``, and the ``*.yaml``/``*.txt`` data next to it). It is stamped on parks
(``ParkInfo.engine_version``), so a job that parked on an engine fault can be retried
once the engine changed (:mod:`snoozehire.spine.engine_retry`).
"""

from __future__ import annotations

import hashlib
from functools import cache
from pathlib import Path

import snoozehire

__all__ = ["current_engine_version"]

_SOURCE_SUFFIXES = frozenset({".py", ".yaml", ".yml", ".txt"})


@cache
def current_engine_version() -> str:
    """``<package version>+<12 hex digits>``: the hash covers each source file's path
    and bytes, in path order. Computed once per process."""
    root = Path(snoozehire.__file__).resolve().parent
    digest = hashlib.sha256()
    files = sorted(
        p
        for p in root.rglob("*")
        if p.suffix in _SOURCE_SUFFIXES and "__pycache__" not in p.parts and p.is_file()
    )
    for path in files:
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:
            continue
        digest.update(b"\0")
    return f"{snoozehire.__version__}+{digest.hexdigest()[:12]}"
