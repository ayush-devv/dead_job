"""Shared building blocks for every contract module (private; import the public names
from the specific contract module instead).

Every contract model forbids unknown fields, so a typo in a config file, a tool call or
a scripted driver result fails loudly instead of being silently dropped (G2, S3).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

__all__ = [
    "ContractModel",
    "FrozenContractModel",
    "Identifier",
    "MemberId",
    "OpportunityId",
    "utc_now",
]


class ContractModel(BaseModel):
    """Base class for all contract models: strict about unknown fields (G2, S3)."""

    model_config = ConfigDict(
        extra="forbid",
        validate_assignment=True,
        str_strip_whitespace=False,
        use_enum_values=False,
    )


class FrozenContractModel(BaseModel, frozen=True):
    """Immutable, hashable value object (identity keys, idempotency keys, claims).

    Subclasses repeat ``frozen=True`` in their class statement so type checkers also
    treat them as frozen and hashable: ``class Key(FrozenContractModel, frozen=True)``.
    """

    model_config = ConfigDict(extra="forbid")


Identifier = Annotated[
    str,
    StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@-]*$"),
]
"""A safe, printable identifier: letters, digits and ``._:@-``; no spaces or slashes.

Tool inputs carry identifiers from untrusted model output, so they are validated
against this pattern before they reach a query or a path (S3, TM2).
"""

MemberId = Identifier
"""Identifies one team member's isolated workspace (TM2). Every query is scoped by it."""

OpportunityId = Identifier
"""Identifies one opportunity record (E1)."""


def utc_now() -> datetime:
    """Return the current time as a timezone-aware UTC datetime.

    Contracts store aware datetimes only, so run windows and cooldowns compare
    correctly across the three supported operating systems (IN2, H10, A8).
    """
    return datetime.now(UTC)
