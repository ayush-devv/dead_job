"""Is the From domain of a message authenticated? (B4, BF4, S3, RFC 8601)

The ``From`` header is written by the sender, so an OTP scoped by sender domain alone can
be spoofed. Before a message may supply an OTP code or link, the receiving server's
verdict must show the From domain is genuine:

* only the **topmost** ``Authentication-Results`` header counts (the receiving server
  prepends its own; anything below it came with the message and may be forged), and
  only when its authserv-id is a trusted one (Gmail: ``mx.google.com``);
* it must report ``dmarc=pass`` with ``header.from`` equal to the From domain, or
  ``dkim=pass`` for a signing domain aligned with it (the same registrable domain,
  relaxed alignment).

Everything else fails closed: no header, an untrusted authserv-id, a fail or a none,
two From headers, or a From header with several addresses.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.utils import getaddresses

from .domains import registrable_domain

__all__ = [
    "DEFAULT_AUTHSERV_IDS",
    "AuthResult",
    "AuthenticationResults",
    "from_domain_authenticated",
    "parse_authentication_results",
]

DEFAULT_AUTHSERV_IDS: tuple[str, ...] = ("mx.google.com",)
"""The authserv-id Gmail stamps on every message it receives."""

_COMMENT = re.compile(r"\([^()]*\)")
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class AuthResult:
    """One ``method=result`` entry with its properties (``header.d`` and so on)."""

    method: str
    result: str
    properties: dict[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True, slots=True)
class AuthenticationResults:
    """A parsed ``Authentication-Results`` header value."""

    authserv_id: str
    results: tuple[AuthResult, ...]


def _strip_comments(value: str) -> str:
    previous = None
    while previous != value:  # innermost first, so nested comments go too
        previous, value = value, _COMMENT.sub(" ", value)
    return value


def _unquote(value: str) -> str:
    return value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value


def parse_authentication_results(value: str) -> AuthenticationResults | None:
    """Parse one header value (RFC 8601), comments and folding removed; None when it has
    no authserv-id."""
    text = _SPACE.sub(" ", _strip_comments(value)).strip()
    head, _, rest = text.partition(";")
    tokens = head.split()
    if not tokens:
        return None
    results: list[AuthResult] = []
    for chunk in rest.split(";"):
        words = chunk.split()
        if not words or "=" not in words[0]:
            continue
        method, _, result = words[0].partition("=")
        properties: dict[str, str] = {}
        for word in words[1:]:
            name, sep, prop = word.partition("=")
            if sep and name:
                properties[name.lower()] = _unquote(prop).strip().lower()
        results.append(
            AuthResult(
                method=method.split("/")[0].strip().lower(),
                result=_unquote(result).strip().lower(),
                properties=properties,
            )
        )
    return AuthenticationResults(authserv_id=tokens[0].lower(), results=tuple(results))


def _aligned(signing_domain: str, from_domain: str) -> bool:
    signing = signing_domain.strip().lower().lstrip("@").rstrip(".")
    if not signing:
        return False
    if signing == from_domain:
        return True
    org = registrable_domain(from_domain)
    return org is not None and registrable_domain(signing) == org


def _dkim_domain(result: AuthResult) -> str:
    domain = result.properties.get("header.d", "")
    if domain:
        return domain
    identity = result.properties.get("header.i", "")
    return identity.rpartition("@")[2]


def _passes(results: AuthenticationResults, from_domain: str) -> bool:
    for item in results.results:
        if item.result != "pass":
            continue
        if item.method == "dmarc" and item.properties.get("header.from", "") == from_domain:
            return True
        if item.method == "dkim" and _aligned(_dkim_domain(item), from_domain):
            return True
    return False


def from_domain_authenticated(
    raw: bytes, from_domain: str, trusted_authserv_ids: Sequence[str] = DEFAULT_AUTHSERV_IDS
) -> bool:
    """True only when the topmost ``Authentication-Results`` header of ``raw``, stamped
    by a trusted server, shows ``from_domain`` passed DMARC or aligned DKIM."""
    domain = from_domain.strip().lower().rstrip(".")
    trusted = {t.strip().lower() for t in trusted_authserv_ids if t.strip()}
    if not domain or not trusted:
        return False
    message = message_from_bytes(raw, policy=policy.compat32)
    senders = message.get_all("From") or []
    if len(senders) != 1 or len(getaddresses([str(senders[0])])) != 1:
        return False
    stamps = message.get_all("Authentication-Results") or []
    if not stamps:
        return False
    parsed = parse_authentication_results(str(stamps[0]))
    if parsed is None or parsed.authserv_id not in trusted:
        return False
    return _passes(parsed, domain)
