"""Registrable domains from the Public Suffix List (B4, BF4).

``careers.acme.co.in`` belongs to ``acme.co.in``, not ``co.in``: keeping the last two
labels would scope an OTP fetch to every ``*.co.in`` sender. The list (ICANN and private
sections, so ``someone.github.io`` stays its own site) ships inside the
``publicsuffixlist`` wheel; nothing is fetched at runtime.
"""

from __future__ import annotations

import ipaddress
from functools import cache

from publicsuffixlist import PublicSuffixList

__all__ = ["registrable_domain"]


@cache
def _psl(icann_only: bool = False) -> PublicSuffixList:
    # An unlisted TLD (``.test``, ``.internal``) counts as a public suffix, so
    # ``acme-careers.test`` is its own registrable domain (the testbed).
    return PublicSuffixList(accept_unknown=True, only_icann=icann_only)


def _is_ip(name: str) -> bool:
    try:
        ipaddress.ip_address(name.strip("[]"))
    except ValueError:
        return False
    return True


def registrable_domain(host: str, *, icann_only: bool = False) -> str | None:
    """The registrable domain ("eTLD+1") of ``host``, lower case, or None when ``host``
    is itself a public suffix (``co.in``, ``github.io``), an IP address or not a domain
    name. ``icann_only`` ignores the private section (``someone.github.io`` ->
    ``github.io``)."""
    name = host.strip().lower().rstrip(".")
    if not name or "." not in name or ".." in name or _is_ip(name):
        return None
    try:
        found = _psl(icann_only).privatesuffix(name)
    except (ValueError, UnicodeError):
        return None
    return found.lower() if found else None
