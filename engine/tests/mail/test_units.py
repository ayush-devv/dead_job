"""Unit tests: settings, parsing, OTP extraction, IMAP helpers (M1, B4, S3, SEC1)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from snoozehire.contracts.config import MailConfig
from snoozehire.contracts.connectors import MailMessage
from snoozehire.contracts.jobs import PortalKind
from snoozehire.mail.imap import _parse_fetch, any_of, imap_date, quote  # pyright: ignore[reportPrivateUsage]
from snoozehire.mail.otp import (
    OtpReadSchedule,
    extract_code,
    extract_link,
    looks_like_otp_mail,
    otp_sender_domains,
    readable_snippet,
    redact_codes,
)
from snoozehire.mail.parse import address_domain, domain_matches, html_to_text, parse_raw
from snoozehire.mail.settings import MailServerSettings, TransportSecurity, is_loopback_host
from tests.mail.fakes import make_email

AT = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)


def _msg(text: str = "", *, subject: str = "", html: str | None = None) -> MailMessage:
    return MailMessage(
        message_id="<m@example.com>",
        from_address="no-reply@greenhouse-mail.io",
        subject=subject,
        received_at=AT,
        text=text,
        html=html,
    )


# ---------------------------------------------------------------- settings


def test_settings_from_config_maps_ports_to_security() -> None:
    config = MailConfig(enabled=True, address="asha.test@example.com", smtp_port=587)
    settings = MailServerSettings.from_config(config)
    assert settings.imap_security is TransportSecurity.TLS
    assert settings.smtp_security is TransportSecurity.STARTTLS
    assert settings.from_address == "asha.test@example.com"
    assert settings.message_id_domain == "example.com"


def test_settings_need_an_address() -> None:
    with pytest.raises(ValueError, match="address"):
        MailServerSettings.from_config(MailConfig())


def test_plain_text_only_on_loopback() -> None:
    with pytest.raises(ValidationError, match="unencrypted"):
        MailServerSettings(
            address="asha.test@example.com",
            imap_host="imap.gmail.com",
            imap_security=TransportSecurity.PLAIN,
        )
    ok = MailServerSettings(
        address="asha.test@example.com",
        imap_host="127.0.0.1",
        imap_security=TransportSecurity.PLAIN,
        smtp_host="localhost",
        smtp_security=TransportSecurity.PLAIN,
    )
    assert ok.imap_security is TransportSecurity.PLAIN


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", True),
        ("localhost", True),
        ("::1", True),
        ("imap.gmail.com", False),
        ("10.0.0.1", False),
    ],
)
def test_is_loopback_host(host: str, expected: bool) -> None:
    assert is_loopback_host(host) is expected


def test_separate_sender_sets_message_id_domain() -> None:
    settings = MailServerSettings(
        address="asha.test@example.com", sender_address="asha@example.net"
    )
    assert settings.from_address == "asha@example.net"
    assert settings.message_id_domain == "example.net"


# ---------------------------------------------------------------- parsing


def test_parse_multipart_keeps_selected_headers_only() -> None:
    email = make_email(
        sender="no-reply@greenhouse-mail.io",
        sender_name="Acme Careers Testbed",
        subject="Update",
        text="Plain body",
        html="<p>HTML <b>body</b></p>",
        headers={"Auto-Submitted": "auto-replied", "X-Secret-Tracking": "abc"},
    )
    message = parse_raw(email.as_bytes())
    assert message.from_address == "no-reply@greenhouse-mail.io"
    assert message.from_name == "Acme Careers Testbed"
    assert message.text == "Plain body"
    assert message.html is not None
    assert "<b>body</b>" in message.html
    assert message.headers == {"Auto-Submitted": "auto-replied"}
    assert message.to == ["asha.test@example.com"]


def test_parse_html_only_and_internal_date_fallback() -> None:
    raw = (
        b"From: Team <team@initech.example>\r\nTo: asha.test@example.com\r\nSubject: Hi\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<html><head><style>p{}</style></head><body><p>Hello&nbsp;Asha</p>"
        b"<script>alert(1)</script></body></html>\r\n"
    )
    message = parse_raw(raw, internal_date=AT)
    assert message.received_at == AT
    assert "Hello" in message.text
    assert "alert" not in message.text
    assert message.message_id.startswith("<sh-")


def test_internal_date_wins_over_sender_date() -> None:
    email = make_email(sender="a@b.example", subject="x", date=AT - timedelta(days=30))
    assert parse_raw(email.as_bytes(), internal_date=AT).received_at == AT
    assert parse_raw(email.as_bytes()).received_at == AT - timedelta(days=30)


def test_encoded_subject_is_decoded() -> None:
    raw = (
        b"From: a@b.example\r\nSubject: =?utf-8?q?Entrevista_t=C3=A9cnica?=\r\n"
        b"Date: Sun, 29 Nov 2026 10:00:00 +0000\r\n\r\nhola\r\n"
    )
    assert parse_raw(raw).subject == "Entrevista técnica"


def test_html_to_text_keeps_lines() -> None:
    assert html_to_text("<div>One</div><div>Two<br>Three</div>") == "One\nTwo\nThree"


@pytest.mark.parametrize(
    ("domain", "allowed", "expected"),
    [
        ("lever.co", "lever.co", True),
        ("hire.lever.co", "lever.co", True),
        ("clever.co", "lever.co", False),
        ("lever.co.evil.example", "lever.co", False),
        ("LEVER.CO", "@lever.co", True),
        ("x.example", "", False),
    ],
)
def test_domain_matches(domain: str, allowed: str, expected: bool) -> None:
    assert domain_matches(domain, allowed) is expected


def test_address_domain() -> None:
    assert address_domain("Team <HR@Initech.Example>") == "initech.example"


# ---------------------------------------------------------------- OTP rules


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("Your verification code is 482913.", "482913"),
        ("Use this one-time passcode: 7712", "7712"),
        ("Your OTP is 123-456. Do not share it.", "123456"),
        ("Security code\n\n  A7K9Q2\n\nexpires soon", "A7K9Q2"),
        ("Enter the following code to sign in: 990011", "990011"),
        ("Your code is 2026 ... no wait, your verification code: 551234", "551234"),
    ],
)
def test_extract_code(text: str, code: str) -> None:
    assert extract_code(_msg(text)) == code


@pytest.mark.parametrize(
    "text",
    [
        "Thanks for applying in 2026. We will be in touch.",
        "Call us at +1-555-0100 about your application",
        "Your verification code is below. CODE",
        "Visit https://example.com/482913 for details",
    ],
)
def test_no_code_without_phrase_or_valid_token(text: str) -> None:
    assert extract_code(_msg(text)) is None


def test_code_from_html_part() -> None:
    message = _msg("", html="<p>Your verification code is <strong>314159</strong></p>")
    assert extract_code(message) == "314159"


def test_extract_link_scoped_to_domains() -> None:
    html = (
        '<a href="https://tracker.example/click?u=verify">x</a>'
        '<a href="https://acme.wd5.myworkday.com/verify?token=t1">Verify</a>'
    )
    message = _msg("", html=html)
    assert (
        extract_link(message, ["myworkday.com"]) == "https://acme.wd5.myworkday.com/verify?token=t1"
    )
    assert extract_link(message, ["greenhouse.io"]) is None


def test_extract_link_needs_a_verification_path() -> None:
    message = _msg("See https://acme.myworkday.com/careers/jobs for more")
    assert extract_link(message, ["myworkday.com"]) is None


def test_looks_like_otp_mail() -> None:
    assert looks_like_otp_mail("Your verification code", "")
    assert looks_like_otp_mail("Sign in", "Your one-time passcode is 1234")
    assert not looks_like_otp_mail("Interview invitation", "Please pick a slot")


def test_redact_codes() -> None:
    text = "Your code is 482913, ref A7K9Q2, year 2026, see you at 10:30."
    redacted = redact_codes(text)
    assert "482913" not in redacted
    assert "A7K9Q2" not in redacted
    assert "2026" in redacted
    assert "code" in redacted


def test_otp_sender_domains() -> None:
    assert otp_sender_domains(PortalKind.GREENHOUSE) == ["greenhouse-mail.io", "greenhouse.io"]
    assert otp_sender_domains(PortalKind.UNKNOWN, "careers.initech.example") == ["initech.example"]
    # The testbed mails from acme-careers.test; numeric hosts add no domain.
    assert otp_sender_domains(PortalKind.TESTBED, "127.0.0.1:8000") == ["acme-careers.test"]
    assert otp_sender_domains(PortalKind.UNKNOWN, "127.0.0.1:8000") == []
    assert "myworkday.com" in otp_sender_domains(PortalKind.WORKDAY, "acme.wd5.myworkday.com")
    # Public-suffix aware: never a bare co.in / co.uk scope (B4).
    assert otp_sender_domains(PortalKind.UNKNOWN, "careers.acme.co.in") == ["acme.co.in"]
    assert otp_sender_domains(PortalKind.UNKNOWN, "jobs.acme.co.uk:443") == ["acme.co.uk"]
    assert otp_sender_domains(PortalKind.UNKNOWN, "co.in") == []
    # A Workday tenant host scopes links to that exact tenant, never every company's
    # tenant on myworkdayjobs.com.
    domains = otp_sender_domains(PortalKind.WORKDAY, "acme.wd5.myworkdayjobs.com")
    assert domains == ["myworkday.com", "workday.com", "acme.wd5.myworkdayjobs.com"]
    other = MailMessage(
        message_id="<m@x>",
        from_address="other@myworkday.com",
        subject="Verify your account",
        text="https://other.wd5.myworkdayjobs.com/en-US/Site/activate/abc123",
        received_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert extract_link(other, domains) is None
    own = other.model_copy(update={"text": other.text.replace("other.", "acme.")})
    assert extract_link(own, domains) == own.text


def test_read_schedule_validation() -> None:
    with pytest.raises(ValueError, match="one or two"):
        OtpReadSchedule(())
    with pytest.raises(ValueError, match="one or two"):
        OtpReadSchedule((1.0, 2.0, 3.0))
    with pytest.raises(ValueError, match="decrease"):
        OtpReadSchedule((60.0, 20.0))


# ---------------------------------------------------------------- IMAP helpers


def test_imap_date_is_locale_independent() -> None:
    assert imap_date(AT.date()) == "29-Nov-2026"


def test_quote_strips_control_characters() -> None:
    assert quote('a"b\\c') == '"a\\"b\\\\c"'
    assert quote("x\r\nA1 LOGOUT") == '"xA1 LOGOUT"'


def test_any_of_nests_or() -> None:
    assert any_of(["A", "B", "C"]) == "OR OR A B C"
    with pytest.raises(ValueError, match="at least one"):
        any_of([])


def test_parse_fetch_handles_uid_after_literal() -> None:
    data: list[object] = [
        (b"1 (BODY[] {5}", b"hello"),
        b' UID 42 INTERNALDATE "29-Nov-2026 10:00:00 +0530")',
        (b'2 (UID 43 INTERNALDATE " 1-Dec-2026 09:00:00 +0000" BODY[] {3}', b"bye"),
        b")",
    ]
    items = _parse_fetch(data)
    assert [(i.uid, i.raw) for i in items] == [(42, b"hello"), (43, b"bye")]
    assert items[0].internal_date == datetime(2026, 11, 29, 4, 30, tzinfo=UTC)
    assert items[1].internal_date == datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def test_readable_snippet_drops_link_noise_and_cuts_at_a_word() -> None:
    # The shape of a real promo's text part: link after link in angle brackets.
    text = (
        "<https://a.example/x> <https://b.example/y>\n Get festive  season savings "
        "<https://c.example/z> on devices. Your code is 482913.\n" + "more words " * 60
    )
    snippet = readable_snippet(text, 120)
    assert "[link]" not in snippet
    assert "<" not in snippet
    assert "http" not in snippet
    assert "482913" not in snippet  # still masked like scrub_text
    assert snippet.startswith("Get festive season savings on devices.")
    assert len(snippet) <= 120
    assert snippet.endswith("…")
    assert not snippet.removesuffix("…").endswith(" ")
    assert readable_snippet("Short text.", 120) == "Short text."
