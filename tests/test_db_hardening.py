from __future__ import annotations

import asyncio
import shutil
import subprocess
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.bootstrap.app import create_app
from app.core.config import Settings
from app.db.engine import Database
from app.models import Slot
from tests.conftest import ROOT, AuthUser, UserFactory, admin_dsn

APP_PASSWORD = "app-role-password-for-tests"


async def test_audit_log_is_append_only_even_for_the_owner(
    client: AsyncClient, alice: AuthUser, db: Database
) -> None:
    await client.post("/api/v1/auth/logout-all", headers=alice.headers)
    async with db.engine.connect() as conn:
        for statement in ("UPDATE audit_log SET action = 'x'", "DELETE FROM audit_log"):
            with pytest.raises(DBAPIError, match="append-only"):
                await conn.execute(text(statement))
            await conn.rollback()


async def test_deleting_a_user_keeps_their_audit_trail(
    client: AsyncClient, admin: AuthUser, alice: AuthUser, db: Database
) -> None:
    await client.post("/api/v1/auth/logout-all", headers=alice.headers)
    await client.delete(f"/api/v1/admin/users/{alice.user.id}", headers=admin.headers)
    async with db.engine.connect() as conn:
        actor = await conn.scalar(
            text("SELECT actor_id FROM audit_log WHERE action = 'auth.logout_all'")
        )
    assert actor == alice.user.id  # attribution survives the deletion


@pytest.fixture
async def app_role_url(database_url: str) -> str:
    """Apply deploy/sql/least_privilege.sql and return a DSN for the app role."""
    sql = await asyncio.to_thread((ROOT / "deploy/sql/least_privilege.sql").read_text)
    sql = sql.replace(":app_password", f"'{APP_PASSWORD}'")
    conn = await asyncpg.connect(admin_dsn(database_url, urlsplit(database_url).path.lstrip("/")))
    try:
        await conn.execute(sql)
    finally:
        await conn.close()
    parts = urlsplit(database_url)
    return urlunsplit(
        parts._replace(netloc=f"slots_app:{APP_PASSWORD}@{parts.hostname}:{parts.port}")
    )


async def test_app_role_can_serve_traffic_but_not_change_schema_or_audit(
    app_role_url: str, settings: Settings, redis: Any, make_user: UserFactory, slot: Slot
) -> None:
    alice = await make_user(email="alice@example.com")
    app_db = Database(app_role_url)
    app = create_app(settings, database=app_db, redis=redis)
    async with (
        LifespanManager(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        booked = await client.post(
            "/api/v1/bookings", json={"slot_id": slot.id}, headers=alice.headers
        )
        assert booked.status_code == 201, booked.text  # normal operation works
        registered = await client.post(
            "/api/v1/auth/register",
            json={"email": "new@example.com", "password": "a-long-enough-pass"},
        )
        assert registered.status_code == 201, registered.text  # token + outbox rows
        assert await app.state.container.outbox.run_once() == 1

    forbidden = [
        "CREATE TABLE evil (id int)",
        "DROP TABLE bookings",
        "ALTER TABLE users ADD COLUMN x int",
        "TRUNCATE bookings",
        "UPDATE audit_log SET action = 'x'",
        "DELETE FROM audit_log",
        "UPDATE alembic_version SET version_num = 'x'",
    ]
    async with app_db.engine.connect() as conn:
        for statement in forbidden:
            with pytest.raises(DBAPIError) as info:
                await conn.execute(text(statement))
            assert "permission denied" in str(info.value) or "must be owner" in str(info.value), (
                statement
            )
            await conn.rollback()
    await app_db.dispose()


@pytest.mark.skipif(shutil.which("psql") is None, reason="needs the psql client")
async def test_audit_log_retention_script(database_url: str, db: Database) -> None:
    async with db.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO audit_log (action, ip, created_at) VALUES "
                "('old', '198.51.100.1', now() - interval '400 days'), "
                "('old', '198.51.100.2', now() - interval '200 days'), "
                "('recent', '198.51.100.3', now() - interval '10 days')"
            )
        )
    dsn = admin_dsn(database_url, urlsplit(database_url).path.lstrip("/"))
    command = [
        "psql",
        dsn,
        "-q",
        "-v",
        "ON_ERROR_STOP=1",
        "-v",
        "retention_days=180",
        "-f",
        str(ROOT / "deploy/sql/purge_audit_log.sql"),
    ]
    result = await asyncio.to_thread(
        subprocess.run, command, capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stderr

    async with db.engine.connect() as conn:
        left = list(await conn.scalars(text("SELECT action FROM audit_log ORDER BY id")))
        assert left == ["recent"]
        with pytest.raises(DBAPIError, match="append-only"):  # protection is back on
            await conn.execute(text("DELETE FROM audit_log"))


async def test_upgrade_leaves_a_schema_from_a_newer_release_alone(database_url: str) -> None:
    """After a rollback the older code starts against a schema migrated by the newer
    release: `alembic upgrade head` must not fail on the revision it does not know."""
    from alembic import command

    from tests.conftest import alembic_config, recreate_database

    parts = urlsplit(database_url)
    url = urlunsplit(parts._replace(path="/slots_test_newer_release"))
    await recreate_database(url)
    config = alembic_config(url)
    await asyncio.to_thread(command.upgrade, config, "head")
    conn = await asyncpg.connect(admin_dsn(url, "slots_test_newer_release"))
    try:
        await conn.execute("UPDATE alembic_version SET version_num = '9999_newer_release'")
        await asyncio.to_thread(command.upgrade, config, "head")
        assert await conn.fetchval("SELECT version_num FROM alembic_version") == (
            "9999_newer_release"
        )
    finally:
        await conn.close()
        admin = await asyncpg.connect(admin_dsn(url))
        await admin.execute("DROP DATABASE IF EXISTS slots_test_newer_release WITH (FORCE)")
        await admin.close()
