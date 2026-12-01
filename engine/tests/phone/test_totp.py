"""Authenticator codes (RFC 6238) and setup keys (B5, SEC1)."""

from __future__ import annotations

import base64
from datetime import UTC, datetime

import pytest

from snoozehire.vault.totp import (
    AuthenticatorKey,
    dumps,
    loads,
    parse_setup_key,
    seconds_left,
    totp,
)

# RFC 6238 Appendix B: one seed per hash, each of the hash's own length.
_SEEDS = {
    "SHA1": b"12345678901234567890",
    "SHA256": b"12345678901234567890123456789012",
    "SHA512": b"1234567890" * 6 + b"1234",
}
_VECTORS = [
    (59, "94287082", "46119246", "90693936"),
    (1111111109, "07081804", "68084774", "25091201"),
    (1111111111, "14050471", "67062674", "99943326"),
    (1234567890, "89005924", "91819424", "93441116"),
    (2000000000, "69279037", "90698825", "38618901"),
    (20000000000, "65353130", "77737706", "47863826"),
]


@pytest.mark.parametrize(("seconds", "sha1", "sha256", "sha512"), _VECTORS)
def test_rfc_6238_vectors(seconds: int, sha1: str, sha256: str, sha512: str) -> None:
    at = datetime.fromtimestamp(seconds, UTC)
    for algorithm, expected in (("SHA1", sha1), ("SHA256", sha256), ("SHA512", sha512)):
        key = AuthenticatorKey(_SEEDS[algorithm], algorithm, digits=8, period=30)
        assert totp(key, at) == expected, algorithm


def _b32(raw: bytes) -> str:
    return base64.b32encode(raw).decode().rstrip("=")


def test_a_pasted_setup_key_with_spaces_and_lower_case() -> None:
    text = " ".join(_b32(_SEEDS["SHA1"]).lower()[i : i + 4] for i in range(0, 32, 4))
    key = parse_setup_key(text)
    assert key.secret == _SEEDS["SHA1"]
    assert (key.algorithm, key.digits, key.period) == ("SHA1", 6, 30)


def test_an_otpauth_link_keeps_its_parameters() -> None:
    secret = _b32(_SEEDS["SHA256"])
    key = parse_setup_key(
        f"otpauth://totp/Initech:asha?secret={secret}&issuer=Initech"
        "&algorithm=SHA256&digits=8&period=60"
    )
    assert (key.algorithm, key.digits, key.period) == ("SHA256", 8, 60)
    assert loads(dumps(key)) == key  # the vault form loses nothing


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not base32 at all!",
        "JBSWY3DP",  # 5 bytes: too short to be a real key
        "otpauth://hotp/Initech?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ&counter=1",
        "otpauth://totp/Initech?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ&digits=12",
        "otpauth://totp/Initech?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ&algorithm=MD5",
    ],
)
def test_bad_keys_are_refused_without_quoting_them(text: str) -> None:
    with pytest.raises(ValueError, match="not an authenticator setup key") as raised:
        parse_setup_key(text)
    if text:
        assert text not in str(raised.value)


def test_the_key_never_shows_in_its_repr() -> None:
    key = parse_setup_key(_b32(_SEEDS["SHA1"]))
    assert _b32(_SEEDS["SHA1"]) not in repr(key)
    assert "1234567890" not in repr(key)


def test_seconds_left_in_the_period() -> None:
    key = AuthenticatorKey(_SEEDS["SHA1"])
    assert seconds_left(key, datetime.fromtimestamp(59, UTC)) == pytest.approx(1)
    assert seconds_left(key, datetime.fromtimestamp(60, UTC)) == pytest.approx(30)
