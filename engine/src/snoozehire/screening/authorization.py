"""Work-authorization filter (BF13, ON4, A4).

Work authorization is recorded per country (ON4). For each country the job could be in,
the rule asks in BF13 order:

1. **Sponsorship:** does the member need a visa sponsor there? Then the JD must say it
   sponsors; silence or "no sponsorship" means skip.
2. **Authorised:** is the member allowed to work there? Then it passes, unless the JD
   demands citizenship the member lacks.
3. **Citizenship:** a citizen passes.

A country with no recorded authorization is skipped: the engine never assumes a member
may work somewhere. The same phrase lists feed the answer provider (resume module).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from snoozehire.contracts.resume import Profile

__all__ = [
    "AuthorizationCheck",
    "JdAuthorizationSignals",
    "check_work_authorization",
    "read_authorization_signals",
]

_NO_SPONSORSHIP = re.compile(
    r"\b(?:no (?:visa )?sponsorship|not (?:able|in a position) to (?:offer |provide )?(?:visa )?"
    r"sponsor|unable to (?:offer |provide )?(?:visa )?sponsor|cannot (?:offer |provide )?"
    r"(?:visa )?sponsor|can ?not sponsor|will not (?:offer |provide )?(?:visa )?sponsor|"
    r"won'?t sponsor|do(?:es)? not (?:offer |provide )?(?:visa )?sponsor|"
    r"without (?:the need for |requiring )?(?:visa |employer )?sponsorship|"
    r"sponsorship (?:is )?not (?:available|offered|provided)|"
    r"not (?:offer|provide) (?:visa )?sponsorship)\b",
    re.IGNORECASE,
)
_SPONSORSHIP_OFFERED = re.compile(
    r"\b(?:visa sponsorship (?:is )?(?:available|offered|provided)|we (?:can|will|do) sponsor|"
    r"sponsorship (?:is )?(?:available|offered|provided)|offer(?:s)? visa sponsorship|"
    r"provide visa sponsorship|visa support|relocation and visa|sponsor(?:ship)? for "
    r"(?:work )?visas?|h-?1b sponsorship available|will sponsor)\b",
    re.IGNORECASE,
)
_CITIZENSHIP = re.compile(
    r"\b(?:citizens only|citizenship (?:is )?required|must be a (?:[a-z.]+ )?citizen|"
    r"only open to (?:[a-z.]+ )?citizens|requires? (?:[a-z.]+ )?citizenship|"
    r"(?:us|u\.s\.) citizenship)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class JdAuthorizationSignals:
    """What a JD says about sponsorship and citizenship (BF13)."""

    no_sponsorship: bool
    sponsorship_offered: bool
    citizenship_required: bool


def read_authorization_signals(text: str) -> JdAuthorizationSignals:
    """Read the sponsorship and citizenship phrases of a JD."""
    no_sponsorship = bool(_NO_SPONSORSHIP.search(text))
    return JdAuthorizationSignals(
        no_sponsorship=no_sponsorship,
        sponsorship_offered=bool(_SPONSORSHIP_OFFERED.search(text)) and not no_sponsorship,
        citizenship_required=bool(_CITIZENSHIP.search(text)),
    )


@dataclass(frozen=True, slots=True)
class AuthorizationCheck:
    """Outcome of the work-authorization rule; ``ok`` False means skip."""

    ok: bool
    detail: str
    countries: tuple[str, ...] = ()


def _country_result(
    country: str, profile: Profile, signals: JdAuthorizationSignals
) -> tuple[bool, str]:
    auth = profile.authorization_for(country)
    if auth is None:
        return False, f"no work authorization recorded for {country}"
    if signals.citizenship_required and not auth.citizen:
        return False, f"the JD requires citizenship; not a citizen of {country}"
    if auth.needs_sponsorship:
        if signals.sponsorship_offered:
            return True, f"needs sponsorship in {country}; the JD offers it"
        why = "says no sponsorship" if signals.no_sponsorship else "does not offer sponsorship"
        return False, f"needs sponsorship in {country}; the JD {why}"
    if auth.authorized or auth.citizen:
        return True, f"authorized to work in {country}"
    return False, f"not authorized to work in {country}"


def check_work_authorization(
    countries: Iterable[str], profile: Profile | None, text: str
) -> AuthorizationCheck:
    """Pass when the member may work in at least one of ``countries`` (BF13).

    ``countries`` are those of the posting's matching locations. With no country known
    (e.g. "remote, anywhere") or no profile, the rule cannot judge and passes.
    """
    codes = tuple(dict.fromkeys(c.upper() for c in countries if c))
    if not codes:
        return AuthorizationCheck(True, "country unknown: work authorization not checked")
    if profile is None:
        return AuthorizationCheck(True, "no profile: work authorization not checked", codes)
    signals = read_authorization_signals(text)
    details: list[str] = []
    for code in codes:
        ok, detail = _country_result(code, profile, signals)
        if ok:
            return AuthorizationCheck(True, detail, codes)
        details.append(detail)
    return AuthorizationCheck(False, "; ".join(details), codes)
