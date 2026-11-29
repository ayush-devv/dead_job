"""Column types shared by the store models (ADR-0009).

Every contract datetime is timezone-aware (``contracts._base.utc_now``). SQLite has no
time zone support, so :class:`UtcDateTime` stores UTC and always returns aware UTC
values; on Postgres it maps to ``timestamptz``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator, TypeEngine

__all__ = ["UtcDateTime", "as_utc"]


def as_utc(value: datetime) -> datetime:
    """Return ``value`` as an aware UTC datetime; refuse naive values."""
    if value.tzinfo is None:
        msg = "naive datetimes are not stored; pass a timezone-aware value"
        raise ValueError(msg)
    return value.astimezone(UTC)


class UtcDateTime(TypeDecorator[datetime]):
    """A timezone-aware datetime column that stores UTC on every database."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        """Use ``timestamptz`` where the database has it, a plain DATETIME elsewhere."""
        if dialect.name == "postgresql":
            return dialect.type_descriptor(DateTime(timezone=True))
        return dialect.type_descriptor(DateTime())

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        """Convert to UTC (naive on SQLite, aware on Postgres)."""
        if value is None:
            return None
        utc = as_utc(value)
        return utc if dialect.name == "postgresql" else utc.replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        """Return an aware UTC datetime."""
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
