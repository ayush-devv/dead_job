"""Authenticator-app codes (RFC 6238 TOTP) for the member's own portal accounts (B5, SEC1).

The member opts in per account by giving the account's authenticator **setup key** (the
text under the QR code, or the ``otpauth://`` link it encodes). It is kept in the vault
next to the account's password, as :func:`dumps` writes it, and only the engine reads
it: it computes the current code and types it (``fill_otp`` with the authenticator
channel); a model never sees the key or the code. The engine never enrols an account
in two-step sign-in on its own.

Standard library only (``hmac``, ``hashlib``, ``base64``). Errors never repeat the key.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import struct
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

__all__ = [
    "AuthenticatorKey",
    "dumps",
    "loads",
    "parse_setup_key",
    "seconds_left",
    "totp",
]

_ALGORITHMS = {"SHA1": hashlib.sha1, "SHA256": hashlib.sha256, "SHA512": hashlib.sha512}
_MIN_KEY_BYTES = 10
"""80 bits: the shortest setup key sites hand out (RFC 4226 asks for at least 128)."""
_INVALID = "this is not an authenticator setup key"


@dataclass(frozen=True, slots=True)
class AuthenticatorKey:
    """One account's TOTP parameters. ``secret`` is the raw key: never log it."""

    secret: bytes
    algorithm: str = "SHA1"
    digits: int = 6
    period: int = 30

    def __repr__(self) -> str:  # never print the key
        return f"AuthenticatorKey(algorithm={self.algorithm}, digits={self.digits})"


def _decode_base32(text: str) -> bytes:
    clean = "".join(text.split()).replace("-", "").upper().rstrip("=")
    if not clean or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567" for c in clean):
        raise ValueError(_INVALID)
    try:
        secret = base64.b32decode(clean + "=" * (-len(clean) % 8))
    except (binascii.Error, ValueError):
        raise ValueError(_INVALID) from None
    if len(secret) < _MIN_KEY_BYTES:
        raise ValueError(_INVALID)
    return secret


def _key(secret: bytes, algorithm: str, digits: int, period: int) -> AuthenticatorKey:
    algorithm = algorithm.upper().replace("-", "")
    if algorithm not in _ALGORITHMS or not 6 <= digits <= 8 or not 15 <= period <= 120:
        raise ValueError(_INVALID)
    return AuthenticatorKey(secret, algorithm, digits, period)


def parse_setup_key(text: str) -> AuthenticatorKey:
    """The key from a pasted setup key (base32, spaces allowed) or an ``otpauth://totp``
    link with its algorithm, digits and period. Raises ValueError without the key."""
    value = text.strip()
    if not value.lower().startswith("otpauth://"):
        return _key(_decode_base32(value), "SHA1", 6, 30)
    parts = urlsplit(value)
    if parts.netloc.lower() != "totp":
        raise ValueError(_INVALID)  # a counter (HOTP) key is not supported
    query = {k.lower(): v[0] for k, v in parse_qs(parts.query).items() if v}
    try:
        digits = int(query.get("digits", "6"))
        period = int(query.get("period", "30"))
    except ValueError:
        raise ValueError(_INVALID) from None
    secret = _decode_base32(query.get("secret", ""))
    return _key(secret, query.get("algorithm", "SHA1"), digits, period)


def totp(key: AuthenticatorKey, at: datetime) -> str:
    """The code ``key`` shows at ``at`` (RFC 6238)."""
    counter = int(at.timestamp()) // key.period
    mac = hmac.new(key.secret, struct.pack(">Q", counter), _ALGORITHMS[key.algorithm]).digest()
    offset = mac[-1] & 0x0F
    number = struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10**key.digits).zfill(key.digits)


def seconds_left(key: AuthenticatorKey, at: datetime) -> float:
    """How long the code at ``at`` stays valid."""
    return key.period - (at.timestamp() % key.period)


def dumps(key: AuthenticatorKey) -> str:
    """The vault form of ``key`` (all parameters, so none is lost)."""
    return json.dumps(
        {
            "secret": base64.b32encode(key.secret).decode().rstrip("="),
            "algorithm": key.algorithm,
            "digits": key.digits,
            "period": key.period,
        }
    )


def loads(value: str) -> AuthenticatorKey:
    """Read what :func:`dumps` wrote. Raises ValueError without the key."""
    try:
        data = json.loads(value)
        return _key(
            _decode_base32(str(data["secret"])),
            str(data.get("algorithm", "SHA1")),
            int(data.get("digits", 6)),
            int(data.get("period", 30)),
        )
    except (KeyError, TypeError, json.JSONDecodeError):
        raise ValueError(_INVALID) from None
