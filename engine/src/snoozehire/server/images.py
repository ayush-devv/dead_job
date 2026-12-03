"""Engine and worker image references (SEC3, ADR-0007 control 8, ADR-0011).

Images are published as ``ghcr.io/ayush-devv/snoozehire-engine`` and ``-worker``,
tagged with the package version; an admin who builds their own points ``install
--registry`` at a registry they run. ``install`` and ``update`` pull the tag,
then **pin the digest** they actually got (``repo@sha256:...``) in ``.env`` and record
it in ``server.json``, so a later ``rollback`` returns to exactly the same images.
No digest is ever hard-coded or guessed here.
"""

from __future__ import annotations

import json
import re
from typing import cast

import snoozehire

from .runner import CommandFailed, CommandRunner
from .state import DEFAULT_IMAGE_REGISTRY, ImageSet

__all__ = [
    "DEFAULT_IMAGE_REGISTRY",
    "ENGINE_REPOSITORY",
    "WORKER_REPOSITORY",
    "default_images",
    "repository_of",
    "resolve_digest",
    "version_tag",
]

ENGINE_REPOSITORY = f"{DEFAULT_IMAGE_REGISTRY}/snoozehire-engine"
WORKER_REPOSITORY = f"{DEFAULT_IMAGE_REGISTRY}/snoozehire-worker"
_TAG_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]")


def version_tag(version: str | None = None) -> str:
    """A Docker tag for a package version (``+`` is not allowed in tags)."""
    raw = version if version is not None else snoozehire.__version__
    tag = _TAG_UNSAFE.sub("-", raw)[:128].lstrip(".-")
    return tag or "latest-dev"


def default_images(tag: str | None = None, registry: str = DEFAULT_IMAGE_REGISTRY) -> ImageSet:
    """Tagged (not yet pinned) references for this package version or ``tag``, from
    ``registry`` (the published one, or the admin's own for images they built)."""
    use = tag or version_tag()
    if _TAG_UNSAFE.search(use):
        msg = f"invalid image tag {use!r}"
        raise ValueError(msg)
    return ImageSet(
        engine=f"{registry}/snoozehire-engine:{use}", worker=f"{registry}/snoozehire-worker:{use}"
    )


def repository_of(reference: str) -> str:
    """``repo`` of ``repo:tag`` or ``repo@sha256:...`` (a registry port is kept)."""
    if "@" in reference:
        return reference.split("@", 1)[0]
    head, sep, tail = reference.rpartition(":")
    return head if sep and "/" not in tail else reference


def resolve_digest(runner: CommandRunner, reference: str) -> str:
    """The pulled image's ``repo@sha256:...`` reference, read from the local daemon."""
    result = runner.run(
        ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", reference],
        timeout_s=60,
    )
    if not result.ok:
        raise CommandFailed(result, f"inspect {reference}")
    try:
        digests = json.loads(result.stdout.strip() or "[]")
    except json.JSONDecodeError:
        digests = []
    repo = repository_of(reference)
    candidates = (
        [d for d in cast("list[object]", digests) if isinstance(d, str)]
        if isinstance(digests, list)
        else []
    )
    for digest in candidates:
        if digest.startswith(f"{repo}@sha256:"):
            return digest
    msg = f"no registry digest found for {reference}; was it pulled from {repo}?"
    raise ValueError(msg)
