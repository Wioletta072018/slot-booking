from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text

from app.core.config import Settings
from app.core.resilience import RetryPolicy
from app.db.cluster import DatabaseCluster
from app.db.engine import Database
from app.models import ActionToken, IdempotencyKey, OutboxEmail, UserSession
from app.repositories.unit_of_work import TransactionRunner
from app.services.maintenance import JANITOR_LOCK_KEY, Janitor
from tests.conftest import AuthUser


def janitor_for(db: Database, settings: Settings, **overrides: Any) -> Janitor:
    runner = TransactionRunner(DatabaseCluster(db), RetryPolicy(1))
    return Janitor(runner, settings.model_copy(update=overrides))


async def _seed(db: Database, user_id: int) -> None:
    now = datetime.now(UTC)
    async with db.session_factory() as s:
        s.add_all(
            [
                IdempotencyKey(
                    user_id=user_id,
                    key="old-key-1",
                    request_hash="h",
                    created_at=now - timedelta(hours=48),
                ),
                IdempotencyKey(user_id=user_id, key="fresh-key-1", request_hash="h"),
                UserSession(
                    id="a" * 32, user_id=user_id, amr=["pwd"], expires_at=now - timedelta(days=3)
                ),
                ActionToken(
                    token_hash="e" * 64,
                    user_id=user_id,
                    purpose="verify_email",
                    expires_at=now - timedelta(days=2),
                ),
                ActionToken(
                    token_hash="f" * 64,
                    user_id=user_id,
                    purpose="verify_email",
                    expires_at=now + timedelta(hours=1),
                ),
                OutboxEmail(
                    recipient="a@example.com",
                    subject="s",
                    body="",
                    sent_at=now - timedelta(days=8),
                    created_at=now - timedelta(days=8),
                ),
                OutboxEmail(
                    recipient="a@example.com",
                    subject="s",
                    body="old but never sent",
                    created_at=now - timedelta(days=8),
                ),
            ]
        )
        await s.commit()


async def _counts(db: Database) -> tuple[int, int]:
    async with db.session_factory() as s:
        keys = await s.scalar(select(func.count()).select_from(IdempotencyKey))
        sessions = await s.scalar(select(func.count()).select_from(UserSession))
    return keys or 0, sessions or 0


async def test_purge_removes_only_expired_rows(
    db: Database, settings: Settings, alice: AuthUser
) -> None:
    await _seed(db, alice.user.id)  # alice's own live session stays
    result = await janitor_for(db, settings).run_once()
    assert result == {
        "idempotency_keys": 1,
        "sessions": 1,
        "action_tokens": 1,
        "outbox_emails": 1,  # the unsent one stays
    }
    assert await _counts(db) == (1, 1)


async def test_only_one_replica_runs_a_round(
    db: Database, settings: Settings, alice: AuthUser
) -> None:
    await _seed(db, alice.user.id)
    async with db.engine.connect() as other_replica:
        tx = await other_replica.begin()
        await other_replica.execute(
            text("SELECT pg_advisory_xact_lock(:k)"), {"k": JANITOR_LOCK_KEY}
        )
        assert await janitor_for(db, settings).run_once() is None  # skipped, no wait
        await tx.rollback()
    assert await _counts(db) == (2, 2)


async def test_loop_runs_and_stops(db: Database, settings: Settings, alice: AuthUser) -> None:
    await _seed(db, alice.user.id)
    stop = asyncio.Event()
    task = asyncio.create_task(janitor_for(db, settings).run(stop))
    for _ in range(50):
        if await _counts(db) == (1, 1):
            break
        await asyncio.sleep(0.02)
    stop.set()
    await asyncio.wait_for(task, timeout=2)
    assert await _counts(db) == (1, 1)


async def test_loop_survives_failing_round(settings: Settings) -> None:
    dead = Database("postgresql+asyncpg://postgres:postgres@127.0.0.1:1/none")
    stop = asyncio.Event()
    task = asyncio.create_task(janitor_for(dead, settings, janitor_interval_seconds=10).run(stop))
    await asyncio.sleep(0.2)  # first round fails (connection refused), loop keeps going
    assert not task.done()
    stop.set()
    await asyncio.wait_for(task, timeout=2)
    await dead.dispose()
