from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from httpx import AsyncClient
from sqlalchemy import select, update

from app.core import totp
from app.core.config import Settings
from app.core.tokens import ALGORITHM, TokenCodec
from app.db.engine import Database
from app.models import AuditLog, SessionToken, User, UserSession
from tests.conftest import PASSWORD, AuthUser, UserFactory, login, login_with_otp


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _audit_actions(db: Database) -> list[str]:
    async with db.session_factory() as s:
        return list(await s.scalars(select(AuditLog.action).order_by(AuditLog.id)))


async def test_register_login_me_flow(client: AsyncClient, db: Database) -> None:
    resp = await client.post(
        "/api/v1/auth/register", json={"email": "  New.User@Example.COM ", "password": PASSWORD}
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body == {
        "id": 1,
        "email": "new.user@example.com",
        "is_admin": False,
        "email_verified": False,
        "mfa_enabled": False,
    }

    tokens = await login(client, "NEW.user@example.com")
    assert tokens["token_type"] == "bearer"
    assert tokens["refresh_token"].startswith("rt_")  # opaque, not a JWT
    me = await client.get("/api/v1/users/me", headers=bearer(tokens["access_token"]))
    assert me.status_code == 200
    assert me.json()["email"] == "new.user@example.com"
    assert await _audit_actions(db) == ["user.registered", "auth.login_succeeded"]


async def test_register_duplicate_email_is_conflict(client: AsyncClient, alice: AuthUser) -> None:
    resp = await client.post(
        "/api/v1/auth/register", json={"email": "ALICE@example.com", "password": PASSWORD}
    )
    assert resp.status_code == 409
    assert resp.json()["code"] == "email_taken"


@pytest.mark.parametrize(
    ("email", "password"),
    [
        ("nope", PASSWORD),
        ("x@example.com", "short"),
        ("x@example.com", "password123"),
        ("x@example.com", "aaaaaaaaaaaa"),
        ("johnsmith@example.com", "JohnSmith-2026!"),
        ("x@example.com", "x" * 129),
    ],
)
async def test_register_password_policy(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/register", json={"email": email, "password": password})
    assert resp.status_code == 422


async def test_login_failures_are_uniform_and_audited(
    client: AsyncClient, alice: AuthUser, db: Database
) -> None:
    wrong = await client.post(
        "/api/v1/auth/login", data={"username": "alice@example.com", "password": "wrong-pass"}
    )
    unknown = await client.post(
        "/api/v1/auth/login", data={"username": "ghost@example.com", "password": PASSWORD}
    )
    for resp in (wrong, unknown):
        assert resp.status_code == 401
        assert resp.json()["code"] == "invalid_credentials"
        assert resp.headers["www-authenticate"] == "Bearer"
        assert resp.headers["cache-control"] == "no-store"
    assert await _audit_actions(db) == ["auth.login_failed", "auth.login_failed"]


async def test_login_lockout_after_failures(client: AsyncClient, alice: AuthUser) -> None:
    form = {"username": "alice@example.com", "password": "wrong-password"}
    for _ in range(5):
        assert (await client.post("/api/v1/auth/login", data=form)).status_code == 401
    locked = await client.post(
        "/api/v1/auth/login", data={"username": "alice@example.com", "password": PASSWORD}
    )
    assert locked.status_code == 429
    assert locked.json()["code"] == "too_many_failed_logins"
    assert int(locked.headers["retry-after"]) > 0


async def test_lockout_does_not_reveal_unknown_emails(client: AsyncClient) -> None:
    form = {"username": "nobody@example.com", "password": "wrong-password"}
    codes = [(await client.post("/api/v1/auth/login", data=form)).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]


async def test_successful_login_resets_failures(client: AsyncClient, alice: AuthUser) -> None:
    bad = {"username": "alice@example.com", "password": "wrong-password"}
    for _ in range(4):
        await client.post("/api/v1/auth/login", data=bad)
    await login(client, "alice@example.com")
    for _ in range(4):
        assert (await client.post("/api/v1/auth/login", data=bad)).status_code == 401


async def test_login_rate_limit_per_ip(client: AsyncClient, settings: Settings) -> None:
    codes = [
        (
            await client.post(
                "/api/v1/auth/login",
                data={"username": f"u{i}@example.com", "password": "wrong-password"},
            )
        ).status_code
        for i in range(settings.login_rate_per_minute + 1)
    ]
    assert codes[-1] == 429
    assert set(codes[:-1]) == {401}


async def test_disabled_user(client: AsyncClient, alice: AuthUser, db: Database) -> None:
    async with db.session_factory() as s:
        await s.execute(update(User).where(User.id == alice.user.id).values(is_active=False))
        await s.commit()
    resp = await client.post(
        "/api/v1/auth/login", data={"username": "alice@example.com", "password": PASSWORD}
    )
    assert resp.status_code == 403
    assert resp.json()["code"] == "account_disabled"
    me = await client.get("/api/v1/users/me", headers=alice.headers)
    assert me.status_code == 401
    assert me.json()["detail"] == "User is disabled"


async def test_me_requires_token(client: AsyncClient) -> None:
    resp = await client.get("/api/v1/users/me")
    assert resp.status_code == 401
    assert resp.json() == {"detail": "Not authenticated", "code": "invalid_token"}


def _forge(settings: Settings, key: Any, *, kid: str, alg: str = ALGORITHM, **claims: Any) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": "1",
        "type": "access",
        "sid": "s",
        "amr": ["pwd"],
        "jti": "x",
        "iat": now,
        "exp": now + timedelta(minutes=5),
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
    }
    payload.update(claims)
    return jwt.encode(
        {k: v for k, v in payload.items() if v is not None},
        key,
        algorithm=alg,
        headers={"kid": kid},
    )


@pytest.fixture
def signing(app: Any) -> tuple[Any, str]:
    keys = app.state.container.keys
    return keys.signing, keys.signing_kid


@pytest.mark.parametrize(
    ("claims", "detail"),
    [
        ({"exp": datetime.now(UTC) - timedelta(hours=1)}, "Token has expired"),
        ({"sub": "not-an-int"}, "Could not validate credentials"),
        ({"aud": "someone-else"}, "Could not validate credentials"),
        ({"iss": "evil"}, "Could not validate credentials"),
        ({"iss": None}, "Could not validate credentials"),
        ({"type": "mfa"}, "Expected access token"),
        ({"sid": None}, "Could not validate credentials"),
    ],
)
async def test_invalid_claims_are_rejected(
    client: AsyncClient,
    alice: AuthUser,
    settings: Settings,
    signing: tuple[Any, str],
    claims: dict[str, Any],
    detail: str,
) -> None:
    key, kid = signing
    token = _forge(
        settings, key, kid=kid, **{"sub": str(alice.user.id), "sid": alice.session_id, **claims}
    )
    resp = await client.get("/api/v1/users/me", headers=bearer(token))
    assert resp.status_code == 401
    assert resp.json()["detail"] == detail


async def test_forged_keys_and_algorithms_are_rejected(
    client: AsyncClient, alice: AuthUser, settings: Settings, signing: tuple[Any, str]
) -> None:
    _, kid = signing
    claims = {"sub": str(alice.user.id), "sid": alice.session_id}
    attacker_key = Ed25519PrivateKey.generate()
    tokens = [
        _forge(settings, attacker_key, kid=kid, **claims),  # right kid, wrong key
        _forge(settings, attacker_key, kid="unknown", **claims),  # unknown kid
        _forge(settings, "a-shared-secret-a-shared-secret-123", kid=kid, alg="HS256", **claims),
        jwt.encode({"sub": str(alice.user.id), "type": "access"}, None, algorithm="none"),
        "abc.def.ghi",
    ]
    for token in tokens:
        assert (await client.get("/api/v1/users/me", headers=bearer(token))).status_code == 401


async def test_jwks_publishes_only_public_keys(
    client: AsyncClient, signing: tuple[Any, str]
) -> None:
    resp = await client.get("/.well-known/jwks.json")
    assert resp.status_code == 200
    (key,) = resp.json()["keys"]
    assert key["kty"] == "OKP"
    assert key["crv"] == "Ed25519"
    assert key["alg"] == "EdDSA"
    assert key["kid"] == signing[1]
    assert "d" not in key  # no private part


async def test_access_token_verifies_with_published_jwk(
    client: AsyncClient, alice: AuthUser
) -> None:
    """What another service / API gateway would do: verify with JWKS only."""
    jwk = (await client.get("/.well-known/jwks.json")).json()["keys"][0]
    public = jwt.PyJWK(jwk).key
    claims = jwt.decode(alice.token, public, algorithms=["EdDSA"], audience="slot-booking-clients")
    assert claims["sub"] == str(alice.user.id)


async def test_key_rotation_keeps_old_tokens_valid(
    settings: Settings, db: Database, redis: Any, alice: AuthUser
) -> None:
    """New signing key + old public key in JWT_ADDITIONAL_PUBLIC_KEYS: tokens signed
    by the old key keep working until they expire - nobody is logged out."""
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport

    from app.bootstrap.app import create_app
    from app.core.crypto import b64url
    from app.core.tokens import KeyRing, raw_public_key

    old_public = b64url(raw_public_key(KeyRing.from_settings(settings).signing.public_key()))
    rotated = settings.model_copy(
        update={
            "jwt_signing_key": settings.jwt_signing_key.__class__("brand-new-key-" + "x" * 40),
            "jwt_additional_public_keys": [old_public],
        }
    )
    app = create_app(rotated, database=db, redis=redis)
    async with (
        LifespanManager(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.get("/api/v1/users/me", headers=alice.headers)).status_code == 200
        assert len((await client.get("/.well-known/jwks.json")).json()["keys"]) == 2
        fresh = await login(client, "alice@example.com")
        header = jwt.get_unverified_header(fresh["access_token"])
        assert (
            header["kid"]
            == app.state.container.keys.signing_kid
            != KeyRing.from_settings(settings).signing_kid
        )


async def test_refresh_rotates_token(client: AsyncClient, alice: AuthUser) -> None:
    first = await login(client, "alice@example.com")
    resp = await client.post("/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert resp.status_code == 200, resp.text
    second = resp.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert (
        await client.get("/api/v1/users/me", headers=bearer(second["access_token"]))
    ).status_code == 200
    third = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": second["refresh_token"]}
    )
    assert third.status_code == 200


async def test_refresh_token_reuse_ends_the_session(
    client: AsyncClient, alice: AuthUser, db: Database
) -> None:
    """Attacker copied R1; the victim already rotated it to R2. Replaying R1 ends the
    session: R2 *and* the session's access tokens stop working."""
    first = await login(client, "alice@example.com")
    rotated = (
        await client.post("/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
    ).json()

    replay = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]}
    )
    assert replay.status_code == 401
    assert "reuse" in replay.json()["detail"]
    victim = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": rotated["refresh_token"]}
    )
    assert victim.status_code == 401
    me = await client.get("/api/v1/users/me", headers=bearer(rotated["access_token"]))
    assert me.status_code == 401
    assert me.json()["detail"] == "Session has ended"
    assert "auth.refresh_token_reuse" in await _audit_actions(db)


async def test_parallel_refresh_with_same_token_wins_once(
    client: AsyncClient, alice: AuthUser
) -> None:
    tokens = await login(client, "alice@example.com")
    responses = await asyncio.gather(
        *(
            client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
            for _ in range(5)
        )
    )
    assert sorted(r.status_code for r in responses) == [200, 401, 401, 401, 401]


async def test_refresh_rejects_unknown_and_expired(
    client: AsyncClient, alice: AuthUser, db: Database
) -> None:
    resp = await client.post("/api/v1/auth/refresh", json={"refresh_token": "rt_" + "x" * 43})
    assert resp.status_code == 401
    tokens = await login(client, "alice@example.com")
    async with db.session_factory() as s:  # absolute session lifetime reached
        await s.execute(
            update(UserSession).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await s.commit()
    resp = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Session has ended"


async def test_refresh_for_disabled_user_fails(
    client: AsyncClient, alice: AuthUser, db: Database
) -> None:
    tokens = await login(client, "alice@example.com")
    async with db.session_factory() as s:
        await s.execute(update(User).where(User.id == alice.user.id).values(is_active=False))
        await s.commit()
    resp = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert resp.status_code == 401
    assert resp.json()["detail"] == "User is not active"


async def test_refresh_tokens_are_stored_hashed(
    client: AsyncClient, alice: AuthUser, db: Database
) -> None:
    tokens = await login(client, "alice@example.com")
    async with db.session_factory() as s:
        hashes = list(await s.scalars(select(SessionToken.token_hash)))
    assert hashes
    assert tokens["refresh_token"] not in hashes
    assert all(len(h) == 64 for h in hashes)  # SHA-256 hex


async def test_logout_ends_session_immediately(client: AsyncClient, alice: AuthUser) -> None:
    tokens = await login(client, "alice@example.com")
    resp = await client.post("/api/v1/auth/logout", json={"refresh_token": tokens["refresh_token"]})
    assert resp.status_code == 204
    # not only the refresh token: the access token of that session is dead too
    assert (
        await client.get("/api/v1/users/me", headers=bearer(tokens["access_token"]))
    ).status_code == 401
    again = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert again.status_code == 401
    garbage = await client.post("/api/v1/auth/logout", json={"refresh_token": "rt_" + "y" * 40})
    assert garbage.status_code == 204  # no token-validity oracle


async def test_logout_all(client: AsyncClient, alice: AuthUser) -> None:
    laptop = await login(client, "alice@example.com")
    phone = await login(client, "alice@example.com")
    assert (
        await client.post("/api/v1/auth/logout-all", headers=bearer(phone["access_token"]))
    ).status_code == 204
    for tokens in (laptop, phone):
        assert (
            await client.get("/api/v1/users/me", headers=bearer(tokens["access_token"]))
        ).status_code == 401
        ref = await client.post(
            "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
        )
        assert ref.status_code == 401
    fresh = await login(client, "alice@example.com")
    assert (
        await client.get("/api/v1/users/me", headers=bearer(fresh["access_token"]))
    ).status_code == 200


async def test_enable_mfa_and_login_with_otp(
    client: AsyncClient, alice: AuthUser, db: Database
) -> None:
    other_device = await login(client, "alice@example.com")
    setup = await client.post("/api/v1/auth/mfa/setup", headers=alice.headers)
    assert setup.status_code == 200
    secret = setup.json()["secret"]
    assert setup.json()["otpauth_uri"].startswith("otpauth://totp/")

    bad = await client.post(
        "/api/v1/auth/mfa/enable", json={"code": "000000"}, headers=alice.headers
    )
    assert bad.status_code == 401
    ok = await client.post(
        "/api/v1/auth/mfa/enable", json={"code": totp.code_at(secret)}, headers=alice.headers
    )
    assert ok.status_code == 204
    # sessions opened before 2FA end; the one that enabled it stays
    assert (
        await client.get("/api/v1/users/me", headers=bearer(other_device["access_token"]))
    ).status_code == 401
    assert (await client.get("/api/v1/users/me", headers=alice.headers)).json()[
        "mfa_enabled"
    ] is True

    challenge = await login(client, "alice@example.com")
    assert challenge["mfa_required"] is True
    assert "access_token" not in challenge
    alice.totp_secret = secret
    # the code used to enable 2FA is spent: wait for the next step instead of reusing it
    reuse = await client.post(
        "/api/v1/auth/login/mfa",
        json={"mfa_token": challenge["mfa_token"], "code": totp.code_at(secret)},
    )
    assert reuse.status_code == 401
    assert reuse.json()["code"] == "invalid_otp"

    async with db.session_factory() as s:  # simulate "30 seconds later"
        await s.execute(update(User).where(User.id == alice.user.id).values(totp_last_step=0))
        await s.commit()
    tokens = await login_with_otp(client, alice)
    assert tokens["access_token"]
    claims = jwt.decode(tokens["access_token"], options={"verify_signature": False})
    assert claims["amr"] == ["pwd", "otp"]


async def test_otp_cannot_be_replayed(client: AsyncClient, make_user: UserFactory) -> None:
    user = await make_user(email="mfa@example.com", mfa=True)
    await login_with_otp(client, user)
    challenge = await login(client, user.user.email)
    assert user.totp_secret
    replay = await client.post(
        "/api/v1/auth/login/mfa",
        json={"mfa_token": challenge["mfa_token"], "code": totp.code_at(user.totp_secret)},
    )
    assert replay.status_code == 401


async def test_otp_guessing_is_locked(client: AsyncClient, make_user: UserFactory) -> None:
    user = await make_user(email="mfa@example.com", mfa=True)
    challenge = await login(client, user.user.email)
    codes = []
    for guess in range(7):
        resp = await client.post(
            "/api/v1/auth/login/mfa",
            json={"mfa_token": challenge["mfa_token"], "code": f"{guess:06d}"},
        )
        codes.append(resp.status_code)
    assert codes[:5] == [401] * 5
    assert codes[-1] == 429


async def test_mfa_token_is_not_an_access_token(
    client: AsyncClient, make_user: UserFactory
) -> None:
    user = await make_user(email="mfa@example.com", mfa=True)
    challenge = await login(client, user.user.email)
    resp = await client.get("/api/v1/users/me", headers=bearer(challenge["mfa_token"]))
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Expected access token"


async def test_mfa_setup_when_already_enabled(client: AsyncClient, admin: AuthUser) -> None:
    resp = await client.post("/api/v1/auth/mfa/setup", headers=admin.headers)
    assert resp.status_code == 409
    assert resp.json()["code"] == "mfa_already_enabled"


async def test_totp_secret_is_encrypted_at_rest(make_user: UserFactory, db: Database) -> None:
    user = await make_user(email="mfa@example.com", mfa=True)
    async with db.session_factory() as s:
        stored = await s.scalar(select(User.totp_secret_enc).where(User.id == user.user.id))
    assert stored
    assert stored.startswith("v2:")
    assert user.totp_secret not in stored


async def test_codec_rejects_tokens_from_other_issuer(
    settings: Settings, codec: TokenCodec
) -> None:
    other = TokenCodec(codec._keys, settings.model_copy(update={"jwt_issuer": "other"}))
    token = other.issue_access(1, "s", ("pwd",)).token
    with pytest.raises(Exception, match="Could not validate"):
        codec.verify_access(token)
