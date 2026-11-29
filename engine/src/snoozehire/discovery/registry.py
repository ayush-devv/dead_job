"""The source registry (X1, X5).

Source adapters register by name. The registry refuses a second adapter with the same
name and an adapter built for a different major contract version (X5), so a stale
contributed adapter fails loudly at start-up instead of misbehaving in a run.

Sources that can open a posting's full JD (for example the LinkedIn source, for cards
and job-alert emails) also implement :class:`JdEnricher`; :meth:`SourceRegistry.enricher_for`
finds the one that handles a posting.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Protocol, cast, runtime_checkable

from snoozehire.contracts.adapters import (
    CONTRACT_VERSION,
    SourceAdapter,
    SourceContext,
)
from snoozehire.contracts.errors import SnoozeHireError
from snoozehire.contracts.jobs import JobPosting, SourceKind

__all__ = ["JdEnricher", "RegistryError", "SourceRegistry", "contract_compatible"]


class RegistryError(SnoozeHireError):
    """A source adapter could not be registered (duplicate name, wrong contract)."""

    code = "source_registry"


@runtime_checkable
class JdEnricher(Protocol):
    """A source that can fetch the full JD of a posting it recognises (A3, BF21)."""

    def can_enrich(self, posting: JobPosting) -> bool:
        """True when this source can open ``posting``'s job page."""
        ...

    async def enrich(self, posting: JobPosting, ctx: SourceContext) -> JobPosting:
        """Return ``posting`` with its JD and apply route filled in. Budgeted sources
        charge the policy layer first and raise when it refuses (S1)."""
        ...


def _major(version: str) -> str:
    return version.strip().split(".", 1)[0]


def contract_compatible(version: str) -> bool:
    """True when an adapter's contract version has the engine's major version (X5)."""
    return _major(version) == _major(CONTRACT_VERSION)


class SourceRegistry:
    """Registered source adapters, by unique name (X1)."""

    def __init__(self) -> None:
        self._adapters: dict[str, SourceAdapter] = {}

    def register(self, adapter: SourceAdapter) -> SourceAdapter:
        """Add ``adapter``; raises :class:`RegistryError` on a duplicate name or an
        incompatible contract version (X5). Returns the adapter."""
        # Contributed adapters are checked at runtime too, not only by the type checker.
        if not isinstance(cast("object", adapter), SourceAdapter):
            msg = f"{adapter!r} does not implement the SourceAdapter contract"
            raise RegistryError(msg)
        name = adapter.name
        if not name:
            raise RegistryError("a source adapter needs a non-empty name")
        if name in self._adapters:
            msg = f"source adapter {name!r} is already registered"
            raise RegistryError(msg)
        if not contract_compatible(adapter.contract_version):
            msg = (
                f"source adapter {name!r} implements contract {adapter.contract_version}, "
                f"the engine speaks {CONTRACT_VERSION}"
            )
            raise RegistryError(msg)
        self._adapters[name] = adapter
        return adapter

    def get(self, name: str) -> SourceAdapter:
        """The adapter called ``name``; raises :class:`RegistryError` when unknown."""
        try:
            return self._adapters[name]
        except KeyError:
            msg = f"no source adapter named {name!r}"
            raise RegistryError(msg) from None

    def for_kind(self, kind: SourceKind) -> list[SourceAdapter]:
        """Adapters of one source kind, in registration order."""
        return [a for a in self._adapters.values() if a.kind is kind]

    def names(self) -> list[str]:
        """Registered names, in registration order."""
        return list(self._adapters)

    def enricher_for(self, posting: JobPosting) -> JdEnricher | None:
        """The first registered source that can open ``posting``'s JD, or None."""
        for adapter in self._adapters.values():
            if isinstance(adapter, JdEnricher) and adapter.can_enrich(posting):
                return adapter
        return None

    def __iter__(self) -> Iterator[SourceAdapter]:
        return iter(list(self._adapters.values()))

    def __len__(self) -> int:
        return len(self._adapters)

    def __contains__(self, name: object) -> bool:
        return name in self._adapters
