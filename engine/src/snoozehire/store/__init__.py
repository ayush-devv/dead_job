"""SQLAlchemy models, member-scoped repositories and the OpportunityStore (E1, X8, TM2, IN4, R1, ADR-0009).

* :class:`Store`: one handle on the database with the shared repositories;
  :meth:`Store.for_member` gives the member-scoped ones (TM2).
* :class:`SqlOpportunityStore`: the :class:`~snoozehire.contracts.jobs.OpportunityStore`.
* :class:`SqlAuditSink`: the :class:`~snoozehire.contracts.policy.AuditSink`.
* :mod:`.migrations`: Alembic upgrades with a backup first (IN4).
* :mod:`.export`: per-member export and delete (PV4).

Owned by the core module (docs/build/BUILD_BRIEF.md section 4).
"""

from __future__ import annotations

from .audit import SqlAuditSink, redact
from .db import Database, lock_member, sqlite_url_for
from .export import delete_member_data, export_member_data
from .migrations import MigrationResult, backup_sqlite, upgrade
from .opportunities import SqlOpportunityStore, new_id
from .repositories import FactBankRepository, MemberRepository, MemberScope

__all__ = [
    "Database",
    "FactBankRepository",
    "MemberRepository",
    "MemberScope",
    "MigrationResult",
    "SqlAuditSink",
    "SqlOpportunityStore",
    "Store",
    "backup_sqlite",
    "delete_member_data",
    "export_member_data",
    "lock_member",
    "new_id",
    "redact",
    "sqlite_url_for",
    "upgrade",
]


class Store:
    """The engine's database with its shared repositories (the engine is the only
    writer, ADR-0003)."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.opportunities = SqlOpportunityStore(db)
        self.audit = SqlAuditSink(db)
        self.members = MemberRepository(db)
        self.fact_banks = FactBankRepository(db)

    @classmethod
    async def open(cls, url: str, *, migrate: bool = True) -> Store:
        """Open ``url`` and, by default, migrate it to the newest schema (IN4)."""
        db = Database.open(url)
        if migrate:
            await upgrade(db)
        return cls(db)

    def for_member(self, member_id: str) -> MemberScope:
        """Repositories bound to ``member_id`` (TM2)."""
        return MemberScope(self.db, member_id)

    async def close(self) -> None:
        """Release the database connections."""
        await self.db.dispose()
