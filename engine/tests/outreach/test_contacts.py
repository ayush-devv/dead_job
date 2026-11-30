"""Contact finding: addresses in posts, pattern guesses, Reacher verification over local
HTTP, catch-all handling, MX, and the O2 genuineness check (O1, O2, BF24)."""

from __future__ import annotations

import httpx
import pytest
import respx
from pydantic import SecretStr

from snoozehire.outreach.addresses import (
    candidate_addresses,
    extract_emails,
    is_disposable,
    is_free_mail,
    is_role_address,
    registrable_domain,
    registrable_label,
)
from snoozehire.outreach.finder import ContactFinder, FinderOutcome
from snoozehire.outreach.genuineness import (
    check_genuineness,
    companies_match,
    company_from_headline,
    domain_matches_company,
)
from snoozehire.outreach.models import ContactSource, VerificationStatus
from snoozehire.outreach.reacher import (
    EmailVerifier,
    MxChecker,
    ReacherClient,
    verification_from_reacher,
)
from tests.outreach.helpers import FakeReacher, RecordingSleeper, serve_reacher

# --------------------------------------------------------------------------- addresses


def test_extract_emails_plain_and_obfuscated() -> None:
    text = (
        "Send your CV to Priya.Raman@AcmeRobotics.example. Or careers [at] acmerobotics "
        "[dot] example, and cc talent(at)acmerobotics(dot)example."
    )
    assert extract_emails(text) == [
        "priya.raman@acmerobotics.example",
        "careers@acmerobotics.example",
        "talent@acmerobotics.example",
    ]
    assert extract_emails("no address here, just @mentions and 5 @ 6") == []


def test_candidates_follow_the_common_patterns() -> None:
    got = candidate_addresses("Dr. Priya Raman (PhD)", "acmerobotics.example")
    assert got[:4] == [
        ("{f}.{l}", "priya.raman@acmerobotics.example"),
        ("{f}{l}", "priyaraman@acmerobotics.example"),
        ("{f}", "priya@acmerobotics.example"),
        ("{fi}{l}", "praman@acmerobotics.example"),
    ]
    assert len(got) == 8
    single = candidate_addresses("Zoë", "globex.example")
    assert single == [("{f}", "zoe@globex.example")]
    assert candidate_addresses("", "globex.example") == []
    assert candidate_addresses("Priya Raman", "not-a-domain") == []


def test_domain_classification() -> None:
    assert is_free_mail("someone_fixture@Gmail.com")
    assert not is_free_mail("lead@globex.example")
    assert is_disposable("x@mailinator.com")
    assert is_role_address("careers@globex.example")
    assert is_role_address("hr.india@globex.example")
    assert not is_role_address("priya.raman@globex.example")
    assert registrable_domain("x@mail.eu.acme.co.in") == "acme.co.in"
    assert registrable_domain("careers.initech.example") == "initech.example"
    assert registrable_label("x@careers.initech.example") == "initech"


# --------------------------------------------------------------------------- Reacher client


def test_reacher_verdicts_map_to_statuses() -> None:
    fake = FakeReacher(mailboxes={"a@acme.example": "safe"}, catch_all_domains=["loose.example"])
    assert verification_from_reacher("a@acme.example", fake.verdict("a@acme.example")).status is (
        VerificationStatus.VERIFIED
    )
    assert verification_from_reacher("b@acme.example", fake.verdict("b@acme.example")).status is (
        VerificationStatus.INVALID
    )
    caught = verification_from_reacher("a@loose.example", fake.verdict("a@loose.example"))
    assert caught.status is VerificationStatus.CATCH_ALL
    assert caught.catch_all
    assert verification_from_reacher("x@y.example", {"is_reachable": "unknown"}).status is (
        VerificationStatus.UNKNOWN
    )
    no_mx = verification_from_reacher(
        "x@y.example", {"is_reachable": "invalid", "mx": {"accepts_mail": False}}
    )
    assert no_mx.status is VerificationStatus.NO_MAIL
    disposable = verification_from_reacher(
        "x@mailinator.com", {"is_reachable": "safe", "misc": {"is_disposable": True}}
    )
    assert disposable.status is VerificationStatus.RISKY
    assert disposable.disposable
    assert verification_from_reacher("x@y.example", "garbage").status is VerificationStatus.UNKNOWN


async def test_reacher_client_over_local_http_sends_the_secret() -> None:
    fake = FakeReacher(mailboxes={"priya.raman@acmerobotics.example": "safe"}, secret="s3cret")
    with serve_reacher(fake) as url:
        async with ReacherClient(url, secret=SecretStr("s3cret")) as client:
            assert isinstance(client, EmailVerifier)
            ok = await client.check("priya.raman@acmerobotics.example")
            bad = await client.check("nobody@acmerobotics.example")
        async with ReacherClient(url) as anonymous:
            denied = await anonymous.check("priya.raman@acmerobotics.example")
    assert ok.status is VerificationStatus.VERIFIED
    assert bad.status is VerificationStatus.INVALID
    assert denied.status is VerificationStatus.UNKNOWN
    assert "401" in denied.detail
    assert fake.headers[0]["x-reacher-secret"] == "s3cret"
    assert fake.requests == ["priya.raman@acmerobotics.example", "nobody@acmerobotics.example"]


async def test_reacher_errors_are_unknown_never_verified() -> None:
    fake = FakeReacher(overrides={"a@acme.example": 500})
    with serve_reacher(fake) as url:
        async with ReacherClient(url) as client:
            server_error = await client.check("a@acme.example")
    assert server_error.status is VerificationStatus.UNKNOWN
    with respx.mock(assert_all_called=False) as router:
        router.post("http://127.0.0.1:9/v0/check_email").mock(side_effect=httpx.ConnectTimeout("t"))
        router.post("http://127.0.0.1:10/v0/check_email").mock(
            return_value=httpx.Response(200, text="not json")
        )
        async with ReacherClient("http://127.0.0.1:9") as client:
            timeout = await client.check("a@acme.example")
        async with ReacherClient("http://127.0.0.1:10") as client:
            garbled = await client.check("a@acme.example")
    assert timeout.status is VerificationStatus.UNKNOWN
    assert "ConnectTimeout" in timeout.detail
    assert garbled.status is VerificationStatus.UNKNOWN


def test_reacher_url_must_be_http() -> None:
    with pytest.raises(ValueError, match="http"):
        ReacherClient("file:///etc/passwd")


# --------------------------------------------------------------------------- finder


class StaticMx:
    def __init__(self, answers: dict[str, bool | None]) -> None:
        self.answers = answers
        self.asked: list[str] = []

    async def has_mx(self, domain: str) -> bool | None:
        self.asked.append(domain)
        return self.answers.get(domain, True)


async def test_published_address_is_verified_before_use() -> None:
    fake = FakeReacher(mailboxes={"priya.raman@acmerobotics.example": "safe"})
    with serve_reacher(fake) as url:
        async with ReacherClient(url) as client:
            finder = ContactFinder(client, sleeper=RecordingSleeper())
            result = await finder.find(
                member_id="asha",
                opportunity_id="opp-1",
                company="Acme Robotics",
                name="Priya Raman",
                published_emails=["someone_fixture@gmail.com", "Priya.Raman@acmerobotics.example"],
            )
    assert result.outcome is FinderOutcome.VERIFIED
    assert result.contact is not None
    assert result.contact.email == "priya.raman@acmerobotics.example"
    assert result.contact.source is ContactSource.POST
    assert result.contact.opportunity_ids == ["opp-1"]
    # The company address is preferred over the personal one, and probed for catch-all.
    assert fake.requests[-1] == "priya.raman@acmerobotics.example"
    assert fake.requests[0].startswith("zz-")


async def test_pattern_guess_stops_at_the_first_verified_address_and_caches_it() -> None:
    fake = FakeReacher(
        mailboxes={"praman@acmerobotics.example": "safe", "lchen@acmerobotics.example": "safe"}
    )
    sleeper = RecordingSleeper()
    with serve_reacher(fake) as url:
        async with ReacherClient(url) as client:
            finder = ContactFinder(client, sleeper=sleeper, spacing_s=2.0)
            first = await finder.find(
                member_id="asha",
                opportunity_id="opp-1",
                company="Acme Robotics",
                name="Priya Raman",
                company_domains=["acmerobotics.example"],
            )
            checks_before = len(fake.requests)
            second = await finder.find(
                member_id="asha",
                opportunity_id="opp-2",
                company="Acme Robotics",
                name="Li Chen",
                company_domains=["acmerobotics.example"],
            )
    assert first.outcome is FinderOutcome.VERIFIED
    assert first.contact is not None
    assert first.contact.email == "praman@acmerobotics.example"
    assert first.contact.pattern == "{fi}{l}"
    assert first.contact.source is ContactSource.PATTERN_GUESS
    # Second person at the same domain: no new probe, the cached pattern goes first.
    assert second.contact is not None
    assert second.contact.email == "lchen@acmerobotics.example"
    assert len(fake.requests) - checks_before == 1
    assert all(w == 2.0 for w in sleeper.waits)


async def test_catch_all_domain_counts_as_unverified() -> None:
    fake = FakeReacher(catch_all_domains=["globex.example"])
    with serve_reacher(fake) as url:
        async with ReacherClient(url) as client:
            finder = ContactFinder(client, sleeper=RecordingSleeper())
            guessed = await finder.find(
                member_id="asha",
                opportunity_id="opp-1",
                company="Globex Systems",
                name="Lee Park",
                company_domains=["globex.example"],
            )
            published = await finder.find(
                member_id="asha",
                opportunity_id="opp-1",
                company="Globex Systems",
                name="Lee Park",
                published_emails=["lee@globex.example"],
            )
    assert guessed.outcome is FinderOutcome.UNVERIFIED
    assert guessed.contact is not None
    assert guessed.contact.verification is not None
    assert guessed.contact.verification.status is VerificationStatus.CATCH_ALL
    assert not guessed.contact.verified
    assert published.outcome is FinderOutcome.UNVERIFIED
    assert published.contact is not None
    assert published.contact.verification is not None
    assert published.contact.verification.status is VerificationStatus.CATCH_ALL


async def test_no_mx_and_unknown_servers_never_verify() -> None:
    fake = FakeReacher(unknown_domains=["slow.example"])
    mx = StaticMx({"nomail.example": False})
    assert isinstance(mx, MxChecker)
    with serve_reacher(fake) as url:
        async with ReacherClient(url) as client:
            finder = ContactFinder(client, mx=mx, sleeper=RecordingSleeper())
            no_mail = await finder.find(
                member_id="asha",
                opportunity_id="opp-1",
                company="Nomail Corp",
                name="Kim Lee",
                company_domains=["nomail.example"],
            )
            slow = await finder.find(
                member_id="asha",
                opportunity_id="opp-1",
                company="Slow Corp",
                name="Kim Lee",
                company_domains=["slow.example"],
            )
    assert no_mail.outcome is FinderOutcome.NO_MAIL
    assert not any(r.endswith("@nomail.example") for r in fake.requests)
    assert slow.outcome is FinderOutcome.NOT_FOUND
    assert "retry later" in slow.detail


async def test_without_a_verifier_guesses_are_never_produced() -> None:
    finder = ContactFinder(None)
    guessed = await finder.find(
        member_id="asha",
        opportunity_id="opp-1",
        company="Acme Robotics",
        name="Priya Raman",
        company_domains=["acmerobotics.example"],
    )
    published = await finder.find(
        member_id="asha",
        opportunity_id="opp-1",
        company="Acme Robotics",
        name="Priya Raman",
        published_emails=["priya.raman@acmerobotics.example"],
    )
    assert guessed.outcome is FinderOutcome.NOT_FOUND
    assert guessed.contact is None
    assert published.outcome is FinderOutcome.UNVERIFIED
    assert published.contact is not None
    assert published.contact.verification is not None
    assert published.contact.verification.status is VerificationStatus.UNCHECKED


async def test_no_domain_and_no_address() -> None:
    finder = ContactFinder(None)
    result = await finder.find(
        member_id="asha",
        opportunity_id=None,
        company="Acme Robotics",
        name="Priya Raman",
        published_emails=["someone_fixture@gmail.com"],
    )
    assert result.outcome is FinderOutcome.UNVERIFIED  # personal address, unchecked
    nothing = await finder.find(member_id="asha", opportunity_id=None, company="Acme", name="P R")
    assert nothing.outcome is FinderOutcome.NO_DOMAIN


async def test_check_budget_limits_verifications() -> None:
    fake = FakeReacher()
    with serve_reacher(fake) as url:
        async with ReacherClient(url) as client:
            finder = ContactFinder(client, sleeper=RecordingSleeper(), max_checks=3)
            result = await finder.find(
                member_id="asha",
                opportunity_id="opp-1",
                company="Acme Robotics",
                name="Priya Raman",
                company_domains=["acmerobotics.example"],
            )
    assert result.outcome is FinderOutcome.NOT_FOUND
    assert len(fake.requests) == 3


# --------------------------------------------------------------------------- genuineness (O2)


def test_company_from_headline() -> None:
    assert company_from_headline("Engineering Manager at Acme Robotics | Hiring") == "Acme Robotics"
    assert company_from_headline("Talent Acquisition @ Globex Systems") == "Globex Systems"
    assert company_from_headline("Founder & CEO, Umbrella Data") == "Umbrella Data"
    assert company_from_headline("Open to work") is None


def test_companies_and_domains_match() -> None:
    assert companies_match("Acme Robotics Pvt. Ltd.", "ACME Robotics")
    assert not companies_match("Globex Systems", "Initech Labs")
    assert domain_matches_company("priya@acmerobotics.example", "Acme Robotics")
    assert domain_matches_company("p@mail.acme-robotics.co.in", "Acme Robotics")
    assert domain_matches_company("x@careers.initech.example", "Initech Labs")
    assert domain_matches_company("x@hire.example", "Initech Labs", ["hire.example"])
    assert not domain_matches_company("p_fixture@gmail.com", "Acme Robotics")
    assert not domain_matches_company("p@globex.example", "Acme Robotics")


def test_genuineness_needs_both_company_and_domain() -> None:
    ok = check_genuineness(
        post_company="Acme Robotics",
        poster_company="Acme Robotics",
        email="priya.raman@acmerobotics.example",
    )
    assert ok.passed
    wrong_company = check_genuineness(
        post_company="Acme Robotics",
        poster_company="Globex Systems",
        email="priya.raman@acmerobotics.example",
    )
    assert not wrong_company.passed
    assert wrong_company.domain_match
    assert not wrong_company.company_match
    personal = check_genuineness(
        post_company="Acme Robotics",
        poster_company="Acme Robotics",
        email="priya_fixture@gmail.com",
    )
    assert not personal.passed
    assert "personal mailbox" in personal.reasons[0]
    unknown = check_genuineness(
        post_company="Acme Robotics", poster_company=None, email="priya.raman@acmerobotics.example"
    )
    assert not unknown.passed
