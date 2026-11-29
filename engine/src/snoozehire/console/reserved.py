"""Identifiers no member may use (TM6, TM9, SEC1).

* ``snoozehire-server`` owns the server-wide vault secrets (WhatsApp business token, app
  secret, Google service account key). A member with that ID would own them too.
* ``snoozehire-global-probe`` was how the admin page read the global kill switch before
  the contracts gained ``KillSwitch.state``; it stays reserved.

The set itself lives in :mod:`snoozehire.contracts.connectors` so every module can
refuse these IDs; this module re-exports it for the console.
"""

from __future__ import annotations

from snoozehire.contracts.connectors import (
    GLOBAL_PROBE_MEMBER,
    RESERVED_MEMBER_IDS,
    is_reserved_member_id,
)

__all__ = ["GLOBAL_PROBE_MEMBER", "RESERVED_MEMBER_IDS", "is_reserved"]


def is_reserved(member_id: str) -> bool:
    """True for IDs reserved by the engine (case-insensitive)."""
    return is_reserved_member_id(member_id)
