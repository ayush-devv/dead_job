"""Per-job tool tokens (ADR-0007 control 1, TM9, S3, SEC1).

Each model run gets one opaque random token. The token itself is a secret: it is
handed to the run (in its MCP config) and never logged, audited or stored. The
service keeps only a SHA-256 digest of it, mapped to the :class:`JobTokenClaims`
(one member, one opportunity, a tool list, an expiry). Revoking a token, or letting it
expire, makes every later call with it fail with
:class:`~snoozehire.contracts.errors.ToolAuthError`.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from pydantic import SecretStr

from snoozehire.contracts._base import MemberId, OpportunityId, utc_now
from snoozehire.contracts.errors import ToolAuthError
from snoozehire.contracts.tools import JobTokenClaims, ToolName

__all__ = ["DEFAULT_TOKEN_TTL", "MAX_TOKEN_TTL", "IssuedToken", "JobTokenService"]

DEFAULT_TOKEN_TTL = timedelta(minutes=30)
"""Default lifetime of a job token; runs revoke theirs earlier when they end."""

MAX_TOKEN_TTL = timedelta(hours=2)
"""Upper bound on any token lifetime (T6: a job never takes more than 30 minutes)."""


def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class IssuedToken:
    """A freshly issued token: the secret for the run and its public claims."""

    token: SecretStr
    claims: JobTokenClaims


class JobTokenService:
    """Issues, verifies and revokes per-job tool tokens (TM9).

    Thread-safe, because the MCP server may run on its own thread. Tokens live in
    memory only: they are useless after the engine process ends, and so is every run
    that held one.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] = utc_now,
        default_ttl: timedelta = DEFAULT_TOKEN_TTL,
        max_ttl: timedelta = MAX_TOKEN_TTL,
    ) -> None:
        if default_ttl <= timedelta(0) or max_ttl < default_ttl:
            msg = "token TTLs must be positive and default_ttl <= max_ttl"
            raise ValueError(msg)
        self._clock = clock
        self._default_ttl = default_ttl
        self._max_ttl = max_ttl
        self._lock = threading.Lock()
        self._claims_by_digest: dict[str, JobTokenClaims] = {}
        self._digest_by_id: dict[str, str] = {}

    def issue(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId | None,
        tools: Iterable[ToolName],
        *,
        ttl: timedelta | None = None,
    ) -> IssuedToken:
        """Issue a token for one run of ``member_id`` on ``opportunity_id``."""
        lifetime = self._default_ttl if ttl is None else ttl
        if lifetime <= timedelta(0) or lifetime > self._max_ttl:
            msg = f"token ttl must be in (0, {self._max_ttl}]"
            raise ValueError(msg)
        raw = secrets.token_urlsafe(32)
        now = self._clock()
        claims = JobTokenClaims(
            token_id=f"tok-{secrets.token_hex(8)}",
            member_id=member_id,
            opportunity_id=opportunity_id,
            tools=frozenset(tools),
            issued_at=now,
            expires_at=now + lifetime,
        )
        digest = _digest(raw)
        with self._lock:
            self._claims_by_digest[digest] = claims
            self._digest_by_id[claims.token_id] = digest
        return IssuedToken(token=SecretStr(raw), claims=claims)

    def verify(self, raw: str | None) -> JobTokenClaims:
        """Return the claims of a live token or raise :class:`ToolAuthError`.

        The error message never contains the token (SEC1).
        """
        if not raw:
            msg = "missing job token"
            raise ToolAuthError(msg)
        with self._lock:
            claims = self._claims_by_digest.get(_digest(raw))
        if claims is None:
            msg = "invalid or revoked job token"
            raise ToolAuthError(msg)
        if claims.is_expired(self._clock()):
            self.revoke(claims.token_id)
            msg = f"job token {claims.token_id} has expired"
            raise ToolAuthError(msg)
        return claims

    def revoke(self, token_id: str) -> bool:
        """Revoke one token; returns False when it was unknown or already revoked."""
        with self._lock:
            digest = self._digest_by_id.pop(token_id, None)
            if digest is None:
                return False
            self._claims_by_digest.pop(digest, None)
            return True

    def revoke_member(self, member_id: MemberId) -> int:
        """Revoke every token of one member (kill switch, member removal). Returns the count."""
        with self._lock:
            ids = [c.token_id for c in self._claims_by_digest.values() if c.member_id == member_id]
        return sum(self.revoke(token_id) for token_id in ids)

    def revoke_all(self) -> int:
        """Revoke every token (global kill switch, shutdown). Returns the count."""
        with self._lock:
            ids = list(self._digest_by_id)
        return sum(self.revoke(token_id) for token_id in ids)

    def purge_expired(self) -> int:
        """Drop expired tokens. Returns how many were removed."""
        now = self._clock()
        with self._lock:
            ids = [c.token_id for c in self._claims_by_digest.values() if c.is_expired(now)]
        return sum(self.revoke(token_id) for token_id in ids)

    @property
    def active_count(self) -> int:
        """Tokens currently issued and not revoked (expired ones included until purged)."""
        with self._lock:
            return len(self._digest_by_id)
