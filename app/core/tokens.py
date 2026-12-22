from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from app.core.config import Settings
from app.core.crypto import b64url, b64url_decode, derive_key
from app.core.errors import InvalidTokenError

ALGORITHM = "EdDSA"
ACCESS = "access"
MFA = "mfa"


def signing_key_from_secret(secret: str) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(derive_key(secret, "jwt-ed25519"))


def raw_public_key(key: Ed25519PublicKey) -> bytes:
    return key.public_bytes(Encoding.Raw, PublicFormat.Raw)


def key_id(key: Ed25519PublicKey) -> str:
    return hashlib.sha256(raw_public_key(key)).hexdigest()[:16]


class KeyRing:
    def __init__(self, signing: Ed25519PrivateKey, extra: list[Ed25519PublicKey]) -> None:
        self.signing = signing
        self.signing_kid = key_id(signing.public_key())
        self.public: dict[str, Ed25519PublicKey] = {self.signing_kid: signing.public_key()}
        for key in extra:
            self.public.setdefault(key_id(key), key)

    @classmethod
    def from_settings(cls, settings: Settings) -> KeyRing:
        extra = [
            Ed25519PublicKey.from_public_bytes(b64url_decode(value))
            for value in settings.jwt_additional_public_keys
        ]
        return cls(signing_key_from_secret(settings.jwt_signing_key.get_secret_value()), extra)

    def jwks(self) -> dict[str, list[dict[str, str]]]:
        return {
            "keys": [
                {
                    "kty": "OKP",
                    "crv": "Ed25519",
                    "x": b64url(raw_public_key(key)),
                    "kid": kid,
                    "use": "sig",
                    "alg": ALGORITHM,
                }
                for kid, key in self.public.items()
            ]
        }


@dataclass(frozen=True, slots=True)
class AccessClaims:
    user_id: int
    session_id: str
    amr: tuple[str, ...]  # RFC 8176 methods: ("pwd",) or ("pwd", "otp")
    expires_at: datetime

    @property
    def mfa(self) -> bool:
        return "otp" in self.amr


@dataclass(frozen=True, slots=True)
class IssuedToken:
    token: str
    expires_at: datetime


class TokenCodec:
    def __init__(self, keys: KeyRing, settings: Settings) -> None:
        self._keys = keys
        self._issuer = settings.jwt_issuer
        self._audience = settings.jwt_audience
        self._access_ttl = timedelta(minutes=settings.access_token_ttl_minutes)
        self._mfa_ttl = timedelta(seconds=settings.mfa_token_ttl_seconds)

    def issue_access(self, user_id: int, session_id: str, amr: tuple[str, ...]) -> IssuedToken:
        return self._issue(
            {"sub": str(user_id), "type": ACCESS, "sid": session_id, "amr": list(amr)},
            self._access_ttl,
        )

    def issue_mfa(self, user_id: int) -> IssuedToken:
        return self._issue({"sub": str(user_id), "type": MFA}, self._mfa_ttl)

    def verify_access(self, token: str) -> AccessClaims:
        claims = self._decode(token, ACCESS)
        sid, amr = claims.get("sid"), claims.get("amr")
        if not isinstance(sid, str) or not isinstance(amr, list):
            raise InvalidTokenError()
        return AccessClaims(
            user_id=_subject(claims),
            session_id=sid,
            amr=tuple(str(a) for a in amr),
            expires_at=datetime.fromtimestamp(claims["exp"], tz=UTC),
        )

    def verify_mfa(self, token: str) -> int:
        return _subject(self._decode(token, MFA))

    def _issue(self, claims: dict[str, Any], ttl: timedelta) -> IssuedToken:
        now = datetime.now(UTC)
        expires_at = now + ttl
        payload = {
            **claims,
            "iss": self._issuer,
            "aud": self._audience,
            "iat": now,
            "exp": expires_at,
            "jti": uuid.uuid4().hex,
        }
        token = jwt.encode(
            payload,
            self._keys.signing,
            algorithm=ALGORITHM,
            headers={"kid": self._keys.signing_kid},
        )
        return IssuedToken(token, expires_at)

    def _decode(self, token: str, expected_type: str) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(token)
            key = self._keys.public.get(str(header.get("kid")))
            if key is None or header.get("alg") != ALGORITHM:
                raise InvalidTokenError()
            claims: dict[str, Any] = jwt.decode(
                token,
                key,
                algorithms=[ALGORITHM],
                issuer=self._issuer,
                audience=self._audience,
                leeway=10,
                options={"require": ["exp", "iat", "sub", "type", "jti", "iss", "aud"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise InvalidTokenError("Token has expired") from exc
        except jwt.PyJWTError as exc:
            raise InvalidTokenError() from exc
        if claims.get("type") != expected_type:
            raise InvalidTokenError(f"Expected {expected_type} token")
        return claims


def _subject(claims: dict[str, Any]) -> int:
    try:
        return int(claims["sub"])
    except (TypeError, ValueError) as exc:
        raise InvalidTokenError() from exc


REFRESH_PREFIX = "rt_"


def new_refresh_token() -> tuple[str, str]:
    """Return ``(token for the client, hash for the database)``."""
    token = REFRESH_PREFIX + secrets.token_urlsafe(32)
    return token, hash_refresh_token(token)


def hash_refresh_token(token: str) -> str:
    # The token has 256 random bits, so a fast unsalted hash is sufficient.
    return hashlib.sha256(token.encode()).hexdigest()


def new_action_token() -> tuple[str, str]:
    """A token for an e-mail link: ``(token for the link, hash for the database)``."""
    token = secrets.token_urlsafe(32)
    return token, hash_refresh_token(token)


def new_session_id() -> str:
    return uuid.uuid4().hex
