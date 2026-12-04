"""OTP scoping against spoofed senders (B4, BF4, S3): public-suffix-aware sender domains
and the receiving server's DMARC / aligned-DKIM verdict before any code is used."""

from __future__ import annotations

from datetime import timedelta
from email.message import EmailMessage

import pytest

from snoozehire.contracts.connectors import OtpRequest
from snoozehire.contracts.jobs import PortalKind
from snoozehire.mail.authn import from_domain_authenticated, parse_authentication_results
from snoozehire.mail.domains import registrable_domain
from snoozehire.mail.otp import otp_sender_domains, otp_sender_name, sender_named
from tests.mail.conftest import NOW, ConnectorFactory
from tests.mail.fakes import FakeGmail, authentication_stamp, fake_settings, make_email

GMAIL_STYLE = (
    "mx.google.com;\r\n"
    "       dkim=pass header.i=@acme.co.in header.s=s1 header.b=Zm9vYmFy;\r\n"
    "       spf=pass (google.com: domain of bounce@mail.acme.co.in designates 192.0.2.10 "
    "as permitted sender; nested (comment) here) smtp.mailfrom=bounce@mail.acme.co.in;\r\n"
    '       dmarc=pass (p=QUARANTINE sp=QUARANTINE dis=NONE) header.from="acme.co.in"'
)


def _code_mail(code: str, sender: str, headers: dict[str, str] | None = None) -> EmailMessage:
    return make_email(
        sender=sender,
        subject="Your verification code",
        text=f"Hi Asha,\n\nYour verification code is {code}.\n",
        headers=headers,
    )


def _raw(message: EmailMessage, stamp: bytes = b"") -> bytes:
    return stamp + message.as_bytes()


# ------------------------------------------------------------------ registrable domains


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("careers.acme.co.in", "acme.co.in"),
        ("jobs.acme.co.uk", "acme.co.uk"),
        ("acme.wd5.myworkday.com", "myworkday.com"),
        ("asha-test.github.io", "asha-test.github.io"),  # private PSL section
        ("mail.acme-careers.test", "acme-careers.test"),
        ("co.in", None),
        ("github.io", None),
        ("127.0.0.1", None),
        ("localhost", None),
    ],
)
def test_registrable_domain_uses_the_public_suffix_list(host: str, expected: str | None) -> None:
    assert registrable_domain(host) == expected


def test_unknown_hosts_never_widen_to_a_public_suffix() -> None:
    assert otp_sender_domains(PortalKind.UNKNOWN, "careers.acme.co.in") == ["acme.co.in"]
    assert otp_sender_domains(PortalKind.UNKNOWN, "jobs.acme.co.uk") == ["acme.co.uk"]
    assert otp_sender_domains(PortalKind.UNKNOWN, "asha-test.github.io") == ["asha-test.github.io"]
    assert otp_sender_domains(PortalKind.UNKNOWN, "github.io") == []


def test_shared_platforms_scope_to_the_exact_host() -> None:
    """A form on docs.google.com says nothing about the employer: never trust every
    google.com sender (real Google sign-in codes)."""
    assert otp_sender_domains(PortalKind.UNKNOWN, "docs.google.com") == ["docs.google.com"]
    assert otp_sender_domains(PortalKind.UNKNOWN, "forms.office.com") == ["forms.office.com"]


# ------------------------------------------------------------------ Authentication-Results


def test_parses_a_folded_gmail_header_with_comments() -> None:
    parsed = parse_authentication_results(GMAIL_STYLE)
    assert parsed is not None
    assert parsed.authserv_id == "mx.google.com"
    methods = {r.method: r for r in parsed.results}
    assert set(methods) == {"dkim", "spf", "dmarc"}
    assert methods["dkim"].result == "pass"
    assert methods["dkim"].properties["header.i"] == "@acme.co.in"
    assert methods["dmarc"].properties["header.from"] == "acme.co.in"
    assert methods["spf"].properties["smtp.mailfrom"] == "bounce@mail.acme.co.in"
    assert parse_authentication_results("   ") is None


def test_dmarc_or_aligned_dkim_pass_is_authenticated() -> None:
    mail = _code_mail("482913", "no-reply@acme.co.in")
    stamp = f"Authentication-Results: {GMAIL_STYLE}\r\n".encode()
    assert from_domain_authenticated(_raw(mail, stamp), "acme.co.in")
    # DKIM alone, signed by a subdomain of the same organisation (relaxed alignment).
    dkim_only = b"Authentication-Results: mx.google.com; dkim=pass header.d=mail.acme.co.in\r\n"
    assert from_domain_authenticated(_raw(mail, dkim_only), "acme.co.in")


@pytest.mark.parametrize(
    "stamp",
    [
        b"",  # no verdict at all
        b"Authentication-Results: mx.google.com; dkim=fail header.d=acme.co.in;"
        b" dmarc=fail header.from=acme.co.in\r\n",
        b"Authentication-Results: mx.google.com; dkim=none; spf=pass smtp.mailfrom=acme.co.in\r\n",
        # A pass for the attacker's own domain is not a pass for the From domain.
        b"Authentication-Results: mx.google.com; dkim=pass header.d=other.co.in;"
        b" dmarc=pass header.from=other.co.in\r\n",
        # An authserv-id that is not the member's receiving server.
        b"Authentication-Results: mx.attacker.example; dmarc=pass header.from=acme.co.in\r\n",
    ],
)
def test_anything_but_a_trusted_pass_fails_closed(stamp: bytes) -> None:
    mail = _code_mail("482913", "no-reply@acme.co.in")
    assert not from_domain_authenticated(_raw(mail, stamp), "acme.co.in")


def test_a_forged_pass_below_the_servers_verdict_is_ignored() -> None:
    forged = {"Authentication-Results": "mx.google.com; dmarc=pass header.from=acme.co.in"}
    mail = _code_mail("482913", "no-reply@acme.co.in", headers=forged)
    real = authentication_stamp("acme.co.in", passed=False, linesep="\n")
    assert not from_domain_authenticated(_raw(mail, real), "acme.co.in")


def test_two_from_headers_fail_closed() -> None:
    mail = _code_mail("482913", "no-reply@acme.co.in")
    raw = b"From: attacker@other.co.in\n" + _raw(mail)
    stamp = authentication_stamp("acme.co.in", linesep="\n")
    assert not from_domain_authenticated(stamp + raw, "acme.co.in")


# ------------------------------------------------------------------ the connector


def _request(domains: list[str]) -> OtpRequest:
    return OtpRequest(
        member_id="asha",
        opportunity_id="opp-1",
        sender_domains=domains,
        requested_at=NOW,
        form_id="apply-form",
        max_reads=1,
    )


async def test_co_in_apply_host_ignores_other_co_in_senders(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    """The reported chain: an unknown-host job on careers.acme.co.in must never pick up a
    (genuine, authenticated) sign-in code from another .co.in service."""
    at = NOW + timedelta(seconds=5)
    gmail.deliver(_code_mail("111111", "no-reply@globex.co.in"), received_at=at)
    domains = otp_sender_domains(PortalKind.UNKNOWN, "careers.acme.co.in")
    assert not (await make_connector().fetch_otp(_request(domains))).found
    gmail.deliver(_code_mail("222222", "careers@acme.co.in"), received_at=at)
    found = await make_connector().fetch_otp(_request(domains))
    assert found.code is not None
    assert found.code.get_secret_value() == "222222"


async def test_spoofed_sender_never_supplies_a_code(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    gmail.spoofed_domains.add("greenhouse-mail.io")
    gmail.deliver(
        _code_mail("333333", "no-reply@greenhouse-mail.io"), received_at=NOW + timedelta(seconds=5)
    )
    result = await make_connector().fetch_otp(_request(["greenhouse-mail.io"]))
    assert not result.found
    assert result.reads_used == 1


@pytest.mark.parametrize(
    ("company", "expected"),
    [
        ("Acme Global", "acmeglobal"),
        ("Acme Global Pvt. Ltd.", "acmeglobal"),
        ("Globex-Labs", "globexlabs"),
        ("Ini", None),  # too short to name a domain safely
        ("", None),
        (None, None),
    ],
)
def test_the_employer_name_used_for_its_mail_domain(
    company: str | None, expected: str | None
) -> None:
    assert otp_sender_name(company) == expected


@pytest.mark.parametrize(
    ("sender", "named"),
    [
        ("acmeglobal.co.in", True),
        ("mail.acmeglobal.com", True),
        ("acme-global.com", True),
        ("acmeglobalhr.com", False),
        ("notacmeglobal.com", False),
        ("acmeglobal.com.evil.test", False),
        ("acmeglobal.github.io", False),  # a PSL private suffix: anyone's subdomain
    ],
)
def test_a_sender_is_named_only_by_its_exact_registrable_label(sender: str, named: bool) -> None:
    assert sender_named(sender, ["acmeglobal"]) is named


async def test_a_spoofed_named_sender_never_supplies_a_code(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    gmail.spoofed_domains.add("acmeglobal.co.in")
    gmail.deliver(
        _code_mail("444444", "careers@acmeglobal.co.in"), received_at=NOW + timedelta(seconds=5)
    )
    request = _request(["oraclecloud.com"]).model_copy(update={"sender_names": ["acmeglobal"]})
    assert not (await make_connector().fetch_otp(request)).found


async def test_unstamped_mail_never_supplies_a_code(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    gmail.deliver(
        _code_mail("444444", "no-reply@greenhouse-mail.io"),
        received_at=NOW + timedelta(seconds=5),
        stamp=False,
    )
    result = await make_connector().fetch_otp(_request(["greenhouse-mail.io"]))
    assert not result.found


async def test_only_the_configured_receiving_server_is_trusted(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    gmail.deliver(
        _code_mail("454545", "no-reply@greenhouse-mail.io"), received_at=NOW + timedelta(seconds=5)
    )
    other = fake_settings(gmail, otp_authserv_ids=("mx.member-server.test",))
    result = await make_connector(settings=other).fetch_otp(_request(["greenhouse-mail.io"]))
    assert not result.found


async def test_newest_authenticated_code_wins_over_a_newer_spoof(
    gmail: FakeGmail, make_connector: ConnectorFactory
) -> None:
    gmail.deliver(
        _code_mail("555555", "no-reply@greenhouse-mail.io"), received_at=NOW + timedelta(seconds=3)
    )
    spoof = _code_mail("666666", "no-reply@greenhouse-mail.io")
    gmail.imap.add(
        authentication_stamp("greenhouse-mail.io", passed=False, linesep="\n") + spoof.as_bytes(),
        internal_date=NOW + timedelta(seconds=9),
    )
    result = await make_connector().fetch_otp(_request(["greenhouse-mail.io"]))
    assert result.code is not None
    assert result.code.get_secret_value() == "555555"
