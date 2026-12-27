from __future__ import annotations

import asyncio
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from asgi_lifespan import LifespanManager
from fakeredis import FakeAsyncRedis
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, TypeAdapter, ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import create_async_engine

from app.bootstrap.app import create_app
from app.core import totp
from app.core.cache import Cache, RedisGateway
from app.core.config import DEV_SECRET, Settings, normalize_database_url
from app.core.resilience import CircuitBreaker
from app.db.base import Base
from app.db.engine import Database
from app.models import Slot, User
from tests.conftest import PASSWORD, AuthUser, UserFactory, alembic_config, login, login_with_otp
from tests.fakes import BrokenRedis, FlakyRedis


def make_cache(redis: Any, hold_ms: int = 0) -> Cache:
    return Cache(
        RedisGateway(redis, CircuitBreaker("t")), prefix="t", default_ttl=10, hold_ms=hold_ms
    )


def client_for(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_api_works_when_redis_is_down(
    settings: Settings, db: Database, slot: Slot, alice: AuthUser
) -> None:
    app = create_app(settings, database=db, redis=BrokenRedis())  # type: ignore[arg-type]
    async with LifespanManager(app), client_for(app) as client:
        url = f"/api/v1/resources/{slot.resource_id}/slots"
        for _ in range(2):
            resp = await client.get(url)
            assert resp.status_code == 200
            assert resp.headers["x-cache"] == "MISS"
        booked = await client.post(
            "/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers
        )
        assert booked.status_code == 201
        ready = (await client.get("/health/ready")).json()
        assert ready["status"] == "ok"
        assert ready["redis"] == "degraded"


async def test_cache_drops_undecodable_entries() -> None:
    cache = make_cache(FakeAsyncRedis())
    adapter = TypeAdapter(list[int])
    await cache.set(cache.build_key("ns", 0, {"a": 1}), b'{"not": "a list"}')
    calls = 0

    async def loader() -> list[int]:
        nonlocal calls
        calls += 1
        return [1, 2]

    assert await cache.get_or_load("ns", {"a": 1}, adapter, loader) == ([1, 2], False)
    assert await cache.get_or_load("ns", {"a": 1}, adapter, loader) == ([1, 2], True)
    assert calls == 1


async def test_cache_survives_data_key_failures() -> None:
    cache = make_cache(FlakyRedis())

    async def loader() -> list[int]:
        return [7]

    for _ in range(2):
        assert await cache.get_or_load("ns", {}, TypeAdapter(list[int]), loader) == ([7], False)


async def test_cache_versions_and_keys() -> None:
    cache = make_cache(FakeAsyncRedis())
    assert cache.build_key("ns", 1, {"b": 2, "a": 1}) == cache.build_key("ns", 1, {"a": 1, "b": 2})
    assert cache.build_key("ns", 1, {"a": 1}) != cache.build_key("ns", 2, {"a": 1})
    await cache.invalidate()
    assert await cache.namespace_state("ns") == (0, False)
    await cache.invalidate("ns")
    assert await cache.namespace_state("ns") == (1, False)


async def test_single_flight_coalesces_concurrent_misses() -> None:
    """Right after an invalidation, 50 concurrent readers cause ONE database load."""
    cache = make_cache(FakeAsyncRedis())
    loads = 0

    async def loader() -> list[int]:
        nonlocal loads
        loads += 1
        await asyncio.sleep(0.05)
        return [42]

    results = await asyncio.gather(
        *(cache.get_or_load("ns", {}, TypeAdapter(list[int]), loader) for _ in range(50))
    )
    assert loads == 1
    assert all(value == [42] for value, _ in results)


async def test_single_flight_propagates_errors_to_all_waiters() -> None:
    cache = make_cache(FakeAsyncRedis())

    async def failing() -> list[int]:
        await asyncio.sleep(0.01)
        raise RuntimeError("db down")

    results = await asyncio.gather(
        *(cache.get_or_load("ns", {}, TypeAdapter(list[int]), failing) for _ in range(5)),
        return_exceptions=True,
    )
    assert all(isinstance(r, RuntimeError) for r in results)


async def test_hold_window_prevents_caching_replica_reads() -> None:
    """Without a fresh loader the hold still keeps results out of the cache."""
    redis = FakeAsyncRedis()
    cache = make_cache(redis, hold_ms=200)
    value = [1]

    async def loader() -> list[int]:
        return list(value)

    await cache.invalidate("ns")  # a write just happened -> hold
    value[:] = [2]  # stale replica would answer something; whatever it is, not cached
    assert await cache.get_or_load("ns", {}, TypeAdapter(list[int]), loader) == ([2], False)
    value[:] = [3]
    assert await cache.get_or_load("ns", {}, TypeAdapter(list[int]), loader) == ([3], False)
    await asyncio.sleep(0.25)  # hold expired: replicas have caught up
    assert await cache.get_or_load("ns", {}, TypeAdapter(list[int]), loader) == ([3], False)
    assert await cache.get_or_load("ns", {}, TypeAdapter(list[int]), loader) == ([3], True)


async def test_hold_reads_from_the_primary() -> None:
    """Right after a write the replica may not have it yet: during the hold the
    fresh loader (primary) answers, and nothing is cached."""
    redis = FakeAsyncRedis()
    cache = make_cache(redis, hold_ms=200)
    calls: list[str] = []

    async def replica() -> list[int]:
        calls.append("replica")
        return [1]  # still the state before the write

    async def primary() -> list[int]:
        calls.append("primary")
        return [2]

    adapter = TypeAdapter(list[int])
    await cache.invalidate("ns")
    assert await cache.get_or_load("ns", {}, adapter, replica, fresh_loader=primary) == (
        [2],
        False,
    )
    await asyncio.sleep(0.25)  # hold over: replicas are within the lag limit again
    assert await cache.get_or_load("ns", {}, adapter, replica, fresh_loader=primary) == (
        [1],
        False,
    )
    assert calls == ["primary", "replica"]


async def test_health_endpoints(client: AsyncClient, settings: Settings) -> None:
    live = (await client.get("/health/live")).json()
    assert live == {"status": "ok", "version": settings.app_version, "commit": "test-commit"}
    ready = await client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json() == {
        "status": "ok",
        "database": "ok",
        "redis": "ok",
        "redis_circuit": "closed",
        "replicas": {},
    }


async def test_ready_hides_topology_from_the_public(
    settings: Settings, db: Database, redis: Any
) -> None:
    app = create_app(
        settings.model_copy(update={"metrics_token": SecretStr("tkn")}), database=db, redis=redis
    )
    async with LifespanManager(app), client_for(app) as client:
        assert (await client.get("/health/ready")).json() == {"status": "ok"}
        detailed = await client.get("/health/ready", headers={"Authorization": "Bearer tkn"})
        assert "redis_circuit" in detailed.json()


async def test_ready_reports_db_down(settings: Settings, redis: Any) -> None:
    dead = Database("postgresql+asyncpg://postgres:postgres@127.0.0.1:1/none")
    app = create_app(settings, database=dead, redis=redis)
    async with LifespanManager(app), client_for(app) as client:
        resp = await client.get("/health/ready")
    await dead.dispose()
    assert resp.status_code == 503
    assert resp.json()["database"] == "down"


async def test_start_page_and_request_id(client: AsyncClient) -> None:
    resp = await client.get("/")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert len(resp.headers["x-request-id"]) == 32


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("postgres://u:p@h:5432/db", "postgresql+asyncpg://u:p@h:5432/db"),
        ("postgresql+asyncpg://u:p@h/db", "postgresql+asyncpg://u:p@h/db"),
        ("postgres://u:p@h/db?sslmode=require", "postgresql+asyncpg://u:p@h/db?ssl=require"),
        ("postgres://u:p@h/db?sslmode=disable", "postgresql+asyncpg://u:p@h/db"),
        (
            "postgres://u:p@h1:5432,h2:5433/db",
            "postgresql+asyncpg://u:p@/db?host=h1%3A5432&host=h2%3A5433&target_session_attrs=read-write",
        ),
    ],
)
def test_normalize_database_url(raw: str, expected: str) -> None:
    assert normalize_database_url(raw) == expected


def test_production_refuses_weak_or_default_secrets() -> None:
    strong = {
        k: f"{k}-" + "x" * 40 for k in ("jwt_signing_key", "session_secret", "data_encryption_key")
    }
    with pytest.raises(ValidationError, match="JWT_SIGNING_KEY"):
        Settings(environment="production")
    with pytest.raises(ValidationError, match="SESSION_SECRET"):
        Settings(environment="production", **{**strong, "session_secret": DEV_SECRET})
    with pytest.raises(ValidationError, match="three different values"):
        Settings(
            environment="production", **{**strong, "session_secret": strong["jwt_signing_key"]}
        )
    with pytest.raises(ValidationError, match="CORS"):
        Settings(environment="production", cors_origins=["*"], **strong)
    with pytest.raises(ValidationError, match="FIRST_ADMIN_PASSWORD"):
        Settings(environment="production", first_admin_password="short-pass", **strong)
    assert Settings(environment="production", **strong).is_production


def test_secrets_can_come_from_files(tmp_path: Any) -> None:
    (tmp_path / "jwt_signing_key").write_text("from-a-mounted-secret-file-" + "y" * 20)
    settings = Settings(_secrets_dir=tmp_path)
    assert settings.jwt_signing_key.get_secret_value().startswith("from-a-mounted")


async def test_admin_bootstrap_takes_over_a_preregistered_email(
    db: Database, settings: Settings, redis: Any, make_user: UserFactory
) -> None:
    """Someone registered FIRST_ADMIN_EMAIL before the bootstrap ran: the account
    must not become an admin that its registrant can use."""
    squatter = await make_user(email="boss@example.com", mfa=True)
    secret = totp.new_secret()
    cfg = settings.model_copy(
        update={
            "first_admin_email": "Boss@Example.com",
            "first_admin_password": SecretStr("s3cret-pass-long"),
            "first_admin_totp_secret": SecretStr(secret),
        }
    )
    app = create_app(cfg, database=db, redis=redis)
    async with LifespanManager(app), client_for(app) as client:
        assert (await client.get("/api/v1/users/me", headers=squatter.headers)).status_code == 401
        resp = await client.post(
            "/api/v1/auth/login", data={"username": "boss@example.com", "password": PASSWORD}
        )
        assert resp.status_code == 401
        challenge = await login(client, "boss@example.com", "s3cret-pass-long")
        assert challenge["mfa_required"]
        resp = await client.post(
            "/api/v1/auth/login/mfa",
            json={"mfa_token": challenge["mfa_token"], "code": totp.code_at(secret)},
        )
        assert resp.status_code == 200


async def test_admin_bootstrap_is_idempotent_and_keeps_totp_state(
    db: Database, settings: Settings, redis: Any
) -> None:
    secret = totp.new_secret()
    cfg = settings.model_copy(
        update={
            "first_admin_email": "root@example.com",
            "first_admin_password": SecretStr("s3cret-pass-long"),
            "first_admin_totp_secret": SecretStr(secret),
        }
    )
    for _ in range(2):
        app = create_app(cfg, database=db, redis=redis)
        async with LifespanManager(app), db.session_factory() as s:
            await s.execute(update(User).values(totp_last_step=12345))
            await s.commit()
    async with db.session_factory() as s:
        users = list(await s.scalars(select(User).where(User.email == "root@example.com")))
    assert len(users) == 1
    assert users[0].is_admin
    assert users[0].mfa_enabled
    assert users[0].totp_last_step == 12345  # an unchanged secret keeps replay protection


async def test_admin_bootstrap_failure_does_not_crash(settings: Settings, redis: Any) -> None:
    dead = Database("postgresql+asyncpg://postgres:postgres@127.0.0.1:1/none")
    cfg = settings.model_copy(
        update={"first_admin_email": "a@b.co", "first_admin_password": SecretStr("long-password-1")}
    )
    app = create_app(cfg, database=dead, redis=redis)
    async with LifespanManager(app), client_for(app) as client:
        assert (await client.get("/health/live")).status_code == 200
    await dead.dispose()


async def test_full_login_with_otp_helper(client: AsyncClient, admin: AuthUser) -> None:
    tokens = await login_with_otp(client, admin)
    stats = await client.get(
        "/api/v1/admin/stats", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert stats.status_code == 200


async def test_models_match_migrations(database_url: str) -> None:
    """Fails if someone changes a model and forgets to write a migration."""
    engine = create_async_engine(database_url)

    def diff(sync_conn: Any) -> list[Any]:
        ctx = MigrationContext.configure(sync_conn, opts={"compare_type": True})
        return compare_metadata(ctx, Base.metadata)

    async with engine.connect() as conn:
        changes = await conn.run_sync(diff)
    await engine.dispose()
    assert changes == []


def test_migrations_downgrade_and_upgrade(database_url: str) -> None:
    cfg = alembic_config(database_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
