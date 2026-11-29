"""Identifiers no member may use (TM6, TM9, SEC1).

* ``snoozehire-server`` owns the server-wide vault secrets (WhatsApp business token, app
  secret, Google service account key). A member with that ID would own them too.
* ``snoozehire-global-probe`` is how the admin page reads the global kill switch.

Until the contracts get a non-member secret scope and a global kill-switch query
(contract change requests), these IDs are refused everywhere a member is created or
signs in.
"""

from __future__ import annotations

from snoozehire.notify.whatsapp import SERVER_SECRETS_OWNER

__all__ = ["GLOBAL_PROBE_MEMBER", "RESERVED_MEMBER_IDS", "is_reserved"]

GLOBAL_PROBE_MEMBER = "snoozehire-global-probe"
"""A member ID that never has its own switch, so ``is_engaged`` on it reports the global
kill switch alone (the KillSwitch contract has no direct global query)."""

RESERVED_MEMBER_IDS: frozenset[str] = frozenset({SERVER_SECRETS_OWNER, GLOBAL_PROBE_MEMBER})


def is_reserved(member_id: str) -> bool:
    """True for IDs reserved by the engine (case-insensitive)."""
    return member_id.strip().lower() in RESERVED_MEMBER_IDS
