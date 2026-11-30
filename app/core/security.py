"""Password hashing, JWT access tokens and HMAC tokens for provider callbacks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import jwt

from app.core.config import get_settings

# ---------------------------------------------------------------------------
# Passwords: scrypt (stdlib, memory-hard). Format: scrypt$n$r$p$salt$hash
# ---------------------------------------------------------------------------
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32)
    return "$".join(
        ["scrypt", str(_SCRYPT_N), str(_SCRYPT_R), str(_SCRYPT_P),
         base64.b64encode(salt).decode(), base64.b64encode(digest).decode()]
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_b64, hash_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        expected = base64.b64decode(hash_b64)
        digest = hashlib.scrypt(
            password.encode(), salt=base64.b64decode(salt_b64), n=int(n), r=int(r), p=int(p), dklen=len(expected)
        )
        return hmac.compare_digest(digest, expected)
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# JWT access tokens
# ---------------------------------------------------------------------------
JWT_ALGORITHM = "HS256"


def create_access_token(user_id: uuid.UUID, organization_id: uuid.UUID, role: str) -> str:
    s = get_settings()
    now = datetime.now(UTC)
    payload = {
        "sub": str(user_id),
        "org": str(organization_id),
        "role": role,
        "iat": now,
        "exp": now + timedelta(minutes=s.access_token_expire_minutes),
        "typ": "access",
    }
    return jwt.encode(payload, s.secret_key.get_secret_value(), algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> dict:
    """Raises jwt.PyJWTError on any problem (expired, bad signature, ...)."""
    payload = jwt.decode(
        token, get_settings().secret_key.get_secret_value(), algorithms=[JWT_ALGORITHM],
        options={"require": ["sub", "org", "exp"]},
    )
    if payload.get("typ") != "access":
        raise jwt.InvalidTokenError("wrong token type")
    return payload


# ---------------------------------------------------------------------------
# Per-call tokens for URLs we hand to the telephony provider.
#
# Exotel documents no signature on StatusCallbacks or the stream WebSocket, so
# we embed an HMAC of the call id (and purpose) in every URL we give Exotel and
# verify it on the way back. Short (32 hex chars) because Exotel limits custom
# stream parameters to 256 characters in total.
# ---------------------------------------------------------------------------
def call_url_token(call_id: uuid.UUID | str, purpose: str) -> str:
    key = get_settings().secret_key.get_secret_value().encode()
    return hmac.new(key, f"{purpose}:{call_id}".encode(), hashlib.sha256).hexdigest()[:32]


def verify_call_url_token(call_id: uuid.UUID | str, purpose: str, token: str | None) -> bool:
    if not token:
        return False
    return hmac.compare_digest(call_url_token(call_id, purpose), token)
