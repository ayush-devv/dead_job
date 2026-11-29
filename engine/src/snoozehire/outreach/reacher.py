"""Email verification through a self-hosted Reacher server, plus MX checks (O1, BF24).

`Reacher <https://github.com/reacherhq/check-if-email-exists>`_ checks whether a mailbox
exists over SMTP without sending mail. It runs as the member's (or the team's) own
container, for example ``http://localhost:8080``, and needs outbound port 25.

* :class:`ReacherClient` calls ``POST /v0/check_email`` and maps the verdict to
  :class:`~snoozehire.outreach.models.EmailVerification`. Any transport or parse error
  is ``unknown``, never ``verified``.
* A **catch-all** domain accepts every address, so a ``safe`` answer proves nothing;
  it is reported as ``catch_all``, which counts as unverified (O1).
* :class:`DnsMxChecker` resolves MX records with dnspython. It talks to real DNS, so it
  is a live-only path; tests inject a fake :class:`MxChecker`.
"""

from __future__ import annotations

from typing import Protocol, cast, runtime_checkable
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from .addresses import is_disposable, is_free_mail, is_role_address
from .models import EmailVerification, VerificationStatus

__all__ = [
    "DnsMxChecker",
    "EmailVerifier",
    "MxChecker",
    "ReacherClient",
    "verification_from_reacher",
]


@runtime_checkable
class EmailVerifier(Protocol):
    """Checks one address (BF24)."""

    @property
    def name(self) -> str:
        """Verifier name recorded on each verification."""
        ...

    async def check(self, email: str) -> EmailVerification:
        """Verify ``email``; never raises for network problems (returns ``unknown``)."""
        ...


@runtime_checkable
class MxChecker(Protocol):
    """Answers whether a domain accepts mail (BF24 "MX")."""

    async def has_mx(self, domain: str) -> bool | None:
        """True/False when known, None when the lookup failed."""
        ...


def _as_dict(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def verification_from_reacher(email: str, payload: object) -> EmailVerification:
    """Map one Reacher JSON verdict to an :class:`EmailVerification`."""
    data = _as_dict(payload)
    reachable = str(data.get("is_reachable", "unknown")).lower()
    misc = _as_dict(data.get("misc"))
    mx = _as_dict(data.get("mx"))
    smtp = _as_dict(data.get("smtp"))
    accepts = mx.get("accepts_mail")
    has_mx = accepts if isinstance(accepts, bool) else None
    catch_all = smtp.get("is_catch_all") is True
    role = misc.get("is_role_account") is True or is_role_address(email)
    disposable = misc.get("is_disposable") is True or is_disposable(email)
    if has_mx is False:
        status = VerificationStatus.NO_MAIL
    elif catch_all and reachable in {"safe", "risky"}:
        status = VerificationStatus.CATCH_ALL
    elif reachable == "safe":
        status = VerificationStatus.VERIFIED
    elif reachable == "risky":
        status = VerificationStatus.RISKY
    elif reachable == "invalid":
        status = VerificationStatus.INVALID
    else:
        status = VerificationStatus.UNKNOWN
    if disposable and status is VerificationStatus.VERIFIED:
        status = VerificationStatus.RISKY
    return EmailVerification(
        email=email.strip().lower(),
        status=status,
        reachable=reachable,
        catch_all=catch_all,
        role_account=role,
        disposable=disposable,
        free_mail=is_free_mail(email),
        has_mx=has_mx,
        verifier="reacher",
    )


class ReacherClient:
    """Async client for a self-hosted Reacher backend (``POST /v0/check_email``)."""

    def __init__(
        self,
        base_url: str,
        *,
        secret: SecretStr | None = None,
        timeout_s: float = 90.0,
        path: str = "/v0/check_email",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            msg = f"reacher_url must be an http(s) URL, got {base_url!r}"
            raise ValueError(msg)
        self._url = base_url.rstrip("/") + path
        self._secret = secret
        self._timeout = timeout_s
        self._client = client
        self._owns_client = client is None

    @property
    def name(self) -> str:
        """Verifier name."""
        return "reacher"

    async def __aenter__(self) -> ReacherClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the HTTP client if this instance created it."""
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def check(self, email: str) -> EmailVerification:
        """Verify one address. Transport, HTTP and JSON errors give ``unknown``."""
        headers = {"Content-Type": "application/json"}
        if self._secret is not None:
            headers["x-reacher-secret"] = self._secret.get_secret_value()
        try:
            response = await self._http().post(self._url, json={"to_email": email}, headers=headers)
        except httpx.HTTPError as exc:
            return _unknown(email, f"reacher request failed ({type(exc).__name__})")
        if response.status_code != 200:
            return _unknown(email, f"reacher answered HTTP {response.status_code}")
        try:
            payload: object = response.json()
        except ValueError:
            return _unknown(email, "reacher answered with invalid JSON")
        return verification_from_reacher(email, payload)


def _unknown(email: str, detail: str) -> EmailVerification:
    return EmailVerification(
        email=email.strip().lower(),
        status=VerificationStatus.UNKNOWN,
        reachable="unknown",
        role_account=is_role_address(email),
        disposable=is_disposable(email),
        free_mail=is_free_mail(email),
        verifier="reacher",
        detail=detail,
    )


class DnsMxChecker:
    """MX lookups with dnspython. **Live only:** it queries real DNS servers."""

    def __init__(self, *, timeout_s: float = 5.0) -> None:
        self._timeout = timeout_s

    async def has_mx(self, domain: str) -> bool | None:
        """True when the domain has MX records, False when it provably has none."""
        import dns.asyncresolver
        import dns.exception
        import dns.resolver

        resolver = dns.asyncresolver.Resolver()
        resolver.lifetime = self._timeout
        try:
            answer = await resolver.resolve(domain, "MX")
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            return False
        except dns.exception.DNSException:
            return None
        return len(answer) > 0
