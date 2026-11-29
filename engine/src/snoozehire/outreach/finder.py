"""Contact finding: the email published in the post, else a work-email pattern guess,
each verified before use (O1, BF24).

Order of work for one poster:

1. Addresses published in the post are tried first (company addresses before personal
   ones). They are still verified: BF24 requires a check before every cold email.
2. Otherwise the poster's name and the company's domain give pattern guesses
   (:data:`~snoozehire.outreach.addresses.PATTERNS`). Without a verifier, guesses are
   never produced as contacts: an unverified guess must not receive mail.
3. Each domain is checked once per finder: MX first (no mail -> stop), then a probe
   with a random address. If the probe is accepted the domain is **catch-all** and no
   answer about it proves anything (O1); the best guess is kept as unverified.
4. The pattern that verified on a domain is cached and tried first next time.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from .addresses import candidate_addresses, is_free_mail, is_role_address, registrable_domain
from .models import Contact, ContactSource, EmailVerification, VerificationStatus, email_domain
from .reacher import EmailVerifier, MxChecker
from .sender import Sleeper

__all__ = ["ContactFinder", "FinderOutcome", "FinderResult"]


class FinderOutcome(StrEnum):
    """What contact finding produced (O1)."""

    VERIFIED = "verified"
    """A contact with a verified address: sendable once genuine (O2)."""
    UNVERIFIED = "unverified"
    """A contact whose address could not be proven (catch-all, risky, unknown, unchecked)."""
    NOT_FOUND = "not_found"
    """No address could be found or verified."""
    NO_MAIL = "no_mail"
    """The domain does not accept mail."""
    NO_DOMAIN = "no_domain"
    """No address in the post and no company domain to guess from."""


@dataclass(frozen=True, slots=True)
class FinderResult:
    """The contact (if any) and how it was found."""

    outcome: FinderOutcome
    contact: Contact | None = None
    checks: int = 0
    detail: str = ""
    tried: tuple[str, ...] = ()


@dataclass(slots=True)
class _DomainInfo:
    has_mx: bool | None = None
    catch_all: bool | None = None
    pattern: str | None = None


@dataclass(slots=True)
class _Budget:
    left: int
    used: int = field(default=0)


class ContactFinder:
    """Finds and verifies a hiring-post author's address (O1, BF24)."""

    def __init__(
        self,
        verifier: EmailVerifier | None,
        *,
        mx: MxChecker | None = None,
        sleeper: Sleeper = asyncio.sleep,
        spacing_s: float = 2.0,
        max_checks: int = 10,
    ) -> None:
        self._verifier = verifier
        self._mx = mx
        self._sleep = sleeper
        self._spacing = spacing_s
        self._max_checks = max_checks
        self._domains: dict[str, _DomainInfo] = {}
        self._checks_done = 0

    async def find(
        self,
        *,
        member_id: str,
        opportunity_id: str | None,
        company: str,
        name: str = "",
        published_emails: Sequence[str] = (),
        company_domains: Sequence[str] = (),
    ) -> FinderResult:
        """Find the best verified address for the poster of one post."""
        budget = _Budget(left=self._max_checks)
        published = _rank_published(published_emails, company_domains)
        tried: list[str] = []
        fallback: FinderResult | None = None
        for address in published:
            tried.append(address)
            verification = await self._verify(address, budget)
            contact = _contact(
                member_id, opportunity_id, company, name, address, ContactSource.POST
            )
            contact = contact.model_copy(update={"verification": verification})
            if verification.verified:
                return FinderResult(
                    FinderOutcome.VERIFIED,
                    contact,
                    budget.used,
                    "published in the post",
                    tuple(tried),
                )
            if verification.status is VerificationStatus.NO_MAIL:
                fallback = fallback or FinderResult(
                    FinderOutcome.NO_MAIL,
                    None,
                    budget.used,
                    "the domain does not accept mail",
                    tuple(tried),
                )
                continue
            if verification.status is not VerificationStatus.INVALID:
                fallback = fallback or FinderResult(
                    FinderOutcome.UNVERIFIED,
                    contact,
                    budget.used,
                    f"published address is {verification.status.value}",
                    tuple(tried),
                )
        if fallback is not None and fallback.outcome is FinderOutcome.UNVERIFIED:
            return fallback
        domain = _guess_domain(published, company_domains)
        if domain is None:
            if fallback is not None:
                return fallback
            return FinderResult(
                FinderOutcome.NO_DOMAIN,
                None,
                budget.used,
                "no address and no company domain",
                tuple(tried),
            )
        guessed = await self._guess(member_id, opportunity_id, company, name, domain, budget, tried)
        if guessed.outcome is FinderOutcome.NOT_FOUND and fallback is not None:
            return fallback
        return guessed

    async def verify(self, email: str) -> EmailVerification:
        """Verify one address, with the domain's MX and catch-all status applied."""
        return await self._verify(email.strip().lower(), _Budget(left=self._max_checks))

    async def _verify(self, email: str, budget: _Budget) -> EmailVerification:
        if self._verifier is None:
            return EmailVerification(
                email=email,
                status=VerificationStatus.UNCHECKED,
                role_account=is_role_address(email),
                free_mail=is_free_mail(email),
                verifier="none",
                detail="no verifier configured (outreach.reacher_url)",
            )
        domain = email_domain(email)
        info = await self._domain_info(domain, budget)
        if info.has_mx is False:
            return EmailVerification(
                email=email,
                status=VerificationStatus.NO_MAIL,
                has_mx=False,
                free_mail=is_free_mail(email),
                verifier=self._verifier.name,
                detail="the domain has no MX record",
            )
        verification = await self._check(email, budget)
        if info.catch_all and verification.status in {
            VerificationStatus.VERIFIED,
            VerificationStatus.RISKY,
        }:
            verification = verification.model_copy(
                update={
                    "status": VerificationStatus.CATCH_ALL,
                    "catch_all": True,
                    "detail": "the domain accepts every address; existence unproven",
                }
            )
        return verification

    # ------------------------------------------------------------------ internals

    async def _check(self, email: str, budget: _Budget) -> EmailVerification:
        assert self._verifier is not None  # noqa: S101 - callers check first
        if budget.left <= 0:
            return EmailVerification(
                email=email,
                status=VerificationStatus.UNKNOWN,
                verifier=self._verifier.name,
                detail="verification budget for this contact used up",
            )
        if self._checks_done > 0 and self._spacing > 0:
            await self._sleep(self._spacing)  # be gentle with mail servers
        self._checks_done += 1
        budget.left -= 1
        budget.used += 1
        return await self._verifier.check(email)

    async def _domain_info(self, domain: str, budget: _Budget) -> _DomainInfo:
        info = self._domains.get(domain)
        if info is not None and info.catch_all is not None:
            return info
        info = info or _DomainInfo()
        if self._mx is not None and info.has_mx is None:
            info.has_mx = await self._mx.has_mx(domain)
        if info.has_mx is not False:
            probe = await self._check(f"zz-{secrets.token_hex(5)}@{domain}", budget)
            if probe.has_mx is False:
                info.has_mx = False
            info.catch_all = probe.catch_all or probe.status in {
                VerificationStatus.VERIFIED,
                VerificationStatus.RISKY,
                VerificationStatus.CATCH_ALL,
            }
        self._domains[domain] = info
        return info

    async def _guess(
        self,
        member_id: str,
        opportunity_id: str | None,
        company: str,
        name: str,
        domain: str,
        budget: _Budget,
        tried: list[str],
    ) -> FinderResult:
        candidates = candidate_addresses(name, domain)
        if not candidates:
            return FinderResult(
                FinderOutcome.NOT_FOUND,
                None,
                budget.used,
                "no usable name for a pattern guess",
                tuple(tried),
            )
        if self._verifier is None:
            return FinderResult(
                FinderOutcome.NOT_FOUND,
                None,
                budget.used,
                "pattern guesses need a verifier (outreach.reacher_url); none is configured",
                tuple(tried),
            )
        info = await self._domain_info(domain, budget)
        if info.has_mx is False:
            return FinderResult(
                FinderOutcome.NO_MAIL,
                None,
                budget.used,
                f"{domain} does not accept mail",
                tuple(tried),
            )
        if info.pattern:
            candidates.sort(key=lambda c: c[0] != info.pattern)
        if info.catch_all:
            pattern, address = candidates[0]
            tried.append(address)
            verification = EmailVerification(
                email=address,
                status=VerificationStatus.CATCH_ALL,
                catch_all=True,
                verifier=self._verifier.name,
                detail="catch-all domain: best pattern guess, unverifiable",
            )
            contact = _contact(
                member_id,
                opportunity_id,
                company,
                name,
                address,
                ContactSource.PATTERN_GUESS,
                pattern,
            )
            contact = contact.model_copy(update={"verification": verification})
            return FinderResult(
                FinderOutcome.UNVERIFIED, contact, budget.used, "catch-all domain", tuple(tried)
            )
        for pattern, address in candidates:
            if budget.left <= 0:
                break
            tried.append(address)
            verification = await self._check(address, budget)
            if verification.status is VerificationStatus.VERIFIED:
                info.pattern = pattern
                contact = _contact(
                    member_id,
                    opportunity_id,
                    company,
                    name,
                    address,
                    ContactSource.PATTERN_GUESS,
                    pattern,
                )
                contact = contact.model_copy(update={"verification": verification})
                return FinderResult(
                    FinderOutcome.VERIFIED, contact, budget.used, f"pattern {pattern}", tuple(tried)
                )
            if verification.status is VerificationStatus.UNKNOWN:
                return FinderResult(
                    FinderOutcome.NOT_FOUND,
                    None,
                    budget.used,
                    "the mail server did not answer; retry later",
                    tuple(tried),
                )
        return FinderResult(
            FinderOutcome.NOT_FOUND, None, budget.used, "no pattern verified", tuple(tried)
        )


def _rank_published(emails: Sequence[str], company_domains: Sequence[str]) -> list[str]:
    """Company addresses first (matching the company's own domains first), personal last."""
    wanted = {registrable_domain(d) for d in company_domains if d}
    unique = list(dict.fromkeys(e.strip().lower() for e in emails if "@" in e))

    def rank(address: str) -> tuple[int, int]:
        on_company_domain = registrable_domain(address) in wanted
        return (0 if on_company_domain else 1 if not is_free_mail(address) else 2, 0)

    return sorted(unique, key=rank)


def _guess_domain(published: Sequence[str], company_domains: Sequence[str]) -> str | None:
    for domain in company_domains:
        clean = domain.strip().lower().removeprefix("www.")
        if clean and "." in clean and not is_free_mail(clean):
            return clean
    for address in published:
        if not is_free_mail(address):
            return email_domain(address)
    return None


def _contact(
    member_id: str,
    opportunity_id: str | None,
    company: str,
    name: str,
    address: str,
    source: ContactSource,
    pattern: str | None = None,
) -> Contact:
    return Contact.create(
        member_id=member_id,
        email=address,
        company=company,
        source=source,
        name=name,
        pattern=pattern,
        opportunity_id=opportunity_id,
    )
