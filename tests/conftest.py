from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from asgi_lifespan import LifespanManager
from fakeredis import FakeAsyncRedis
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import text

from app.bootstrap.app import create_app
from app.core import totp
from app.core.config import Settings, normalize_database_url
from app.core.crypto import SecretBox
from app.core.passwords import hash_password
from app.core.tokens import KeyRing, TokenCodec, new_session_id
from app.db.engine import Database
from app.models import Resource, Slot, User, UserSession
from tests.fakes import MemoryMailer

os.environ.setdefault("ENVIRONMENT", "test")  # any Settings() built during tests

ROOT = Path(__file__).resolve().parent.parent
TEST_DATABASE_URL = normalize_database_url(
    os.getenv(
        "TEST_DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/slots_test"
    )
)
PASSWORD = "correct-horse-battery"
_PASSWORD_HASH = hash_password(PASSWORD)  # hash once: Argon2 is slow by design
TRUNCATE = (
    "TRUNCATE idempotency_keys, audit_log, session_tokens, user_sessions, bookings, "
    "slots, resources, action_tokens, outbox_emails, users RESTART IDENTITY CASCADE"
)


def admin_dsn(url: str, database: str = "postgres") -> str:
    parts = urlsplit(url.replace("postgresql+asyncpg://", "postgresql://"))
    return urlunsplit(parts._replace(path=f"/{database}"))


async def recreate_database(url: str) -> None:
    name = urlsplit(url).path.lstrip("/")
    conn = await asyncpg.connect(admin_dsn(url))
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()


def alembic_config(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.attributes["database_url"] = url
    cfg.attributes["configure_logger"] = False
    return cfg


@pytest.fixture(scope="session")
def database_url() -> str:
    asyncio.run(recreate_database(TEST_DATABASE_URL))
    command.upgrade(alembic_config(TEST_DATABASE_URL), "head")
    return TEST_DATABASE_URL


@pytest.fixture
async def db(database_url: str) -> AsyncIterator[Database]:
    database = Database(database_url, pool_size=30, max_overflow=10)
    yield database
    async with database.engine.begin() as conn:
        await conn.execute(text(TRUNCATE))
    await database.dispose()


@pytest.fixture
async def redis() -> AsyncIterator[Redis]:
    url = os.getenv("TEST_REDIS_URL")
    client: Redis = Redis.from_url(url) if url else FakeAsyncRedis()
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.fixture(scope="session")
def secret_values() -> dict[str, str]:
    return {name: secrets.token_urlsafe(40) for name in ("jwt", "session", "data")}


@pytest.fixture
def settings(database_url: str, secret_values: dict[str, str]) -> Settings:
    return Settings(
        environment="test",
        database_url=database_url,
        jwt_signing_key=secret_values["jwt"],
        session_secret=secret_values["session"],
        data_encryption_key=secret_values["data"],
        access_token_ttl_minutes=5,
        cache_ttl_seconds=60,
        log_level="WARNING",
        first_admin_email=None,
        first_admin_password=None,
        janitor_enabled=False,
        outbox_worker_enabled=False,
        public_url="https://slots.example.com",
        git_commit="test-commit",
    )


@pytest.fixture
def codec(settings: Settings) -> TokenCodec:
    return TokenCodec(KeyRing.from_settings(settings), settings)


@pytest.fixture
def mailer() -> MemoryMailer:
    return MemoryMailer()


@pytest.fixture
async def app(
    settings: Settings, db: Database, redis: Redis, mailer: MemoryMailer
) -> AsyncIterator[Any]:
    application = create_app(settings, database=db, redis=redis, mailer=mailer)
    async with LifespanManager(application):
        yield application


@pytest.fixture
async def client(app: Any) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@dataclass
class AuthUser:
    user: User
    token: str
    session_id: str
    totp_secret: str | None = None

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


UserFactory = Callable[..., Awaitable[AuthUser]]


@pytest.fixture
def make_user(db: Database, settings: Settings, codec: TokenCodec) -> UserFactory:
    """A user with an open session and a valid access token. Admins get 2FA and a
    session confirmed with an OTP (``amr`` pwd+otp) - what admin routes require."""
    counter = 0
    box = SecretBox(settings.data_encryption_key.get_secret_value())

    async def factory(
        *,
        email: str | None = None,
        is_admin: bool = False,
        mfa: bool | None = None,
        verified: bool = False,
    ) -> AuthUser:
        nonlocal counter
        counter += 1
        mfa = is_admin if mfa is None else mfa
        secret = totp.new_secret() if mfa else None
        session_id = new_session_id()
        amr = ["pwd", "otp"] if mfa else ["pwd"]
        async with db.session_factory() as session:
            user = User(
                email=email or f"user{counter}@example.com",
                hashed_password=_PASSWORD_HASH,
                is_admin=is_admin,
                email_verified_at=datetime.now(UTC) if verified else None,
            )
            session.add(user)
            await session.flush()
            if secret:
                user.totp_secret_enc = box.encrypt(secret, context=f"user:{user.id}:totp")
                user.totp_enabled_at = datetime.now(UTC)
            session.add(
                UserSession(
                    id=session_id,
                    user_id=user.id,
                    amr=amr,
                    expires_at=datetime.now(UTC) + timedelta(days=1),
                )
            )
            await session.commit()
        token = codec.issue_access(user.id, session_id, tuple(amr)).token
        return AuthUser(user, token, session_id, secret)

    return factory


@pytest.fixture
async def admin(make_user: UserFactory) -> AuthUser:
    return await make_user(email="admin@example.com", is_admin=True)


@pytest.fixture
async def alice(make_user: UserFactory) -> AuthUser:
    return await make_user(email="alice@example.com")


@pytest.fixture
async def bob(make_user: UserFactory) -> AuthUser:
    return await make_user(email="bob@example.com")


@pytest.fixture
async def resource(db: Database) -> Resource:
    async with db.session_factory() as session:
        res = Resource(name="Meeting room A", description="8 seats, projector")
        session.add(res)
        await session.commit()
    return res


SlotFactory = Callable[..., Awaitable[Slot]]


def future(hours: float = 24) -> datetime:
    return (datetime.now(UTC) + timedelta(hours=hours)).replace(microsecond=0)


@pytest.fixture
def make_slot(db: Database, resource: Resource) -> SlotFactory:
    """Creates slots directly in the DB (bypassing API validation), so tests can
    also create slots in the past."""
    offset = 0

    async def factory(
        *,
        capacity: int = 1,
        starts_at: datetime | None = None,
        duration: timedelta = timedelta(hours=1),
        resource_id: int | None = None,
    ) -> Slot:
        nonlocal offset
        if starts_at is None:
            offset += 2
            starts_at = future(24 + offset)
        async with db.session_factory() as session:
            slot = Slot(
                resource_id=resource_id or resource.id,
                starts_at=starts_at,
                ends_at=starts_at + duration,
                capacity=capacity,
            )
            session.add(slot)
            await session.commit()
        return slot

    return factory


@pytest.fixture
async def slot(make_slot: SlotFactory) -> Slot:
    return await make_slot(capacity=1)


async def login(client: AsyncClient, email: str, password: str = PASSWORD) -> dict[str, Any]:
    resp = await client.post("/api/v1/auth/login", data={"username": email, "password": password})
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


async def login_with_otp(client: AsyncClient, user: AuthUser) -> dict[str, Any]:
    challenge = await login(client, user.user.email)
    assert challenge["mfa_required"] is True
    assert user.totp_secret is not None
    resp = await client.post(
        "/api/v1/auth/login/mfa",
        json={"mfa_token": challenge["mfa_token"], "code": totp.code_at(user.totp_secret)},
    )
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body
