from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from app.core.config import Settings
from app.repositories.unit_of_work import TransactionRunner, UnitOfWork

logger = logging.getLogger(__name__)

JANITOR_LOCK_KEY = 7_281_903_442


class Janitor:
    def __init__(self, tx: TransactionRunner, settings: Settings) -> None:
        self._tx = tx
        self._settings = settings

    async def run_once(self) -> dict[str, int] | None:
        """One round; None when another process holds the lock."""
        now = datetime.now(UTC)

        async def work(uow: UnitOfWork) -> dict[str, int] | None:
            locked = await uow.session.scalar(
                select(func.pg_try_advisory_xact_lock(JANITOR_LOCK_KEY))
            )
            if not locked:
                return None
            keys = await uow.idempotency.purge(
                now - timedelta(hours=self._settings.idempotency_ttl_hours)
            )
            sessions = await uow.sessions.purge(now - timedelta(days=1))
            tokens = await uow.tokens.purge(now - timedelta(days=1))
            emails = await uow.outbox.purge(now - timedelta(days=7))
            return {
                "idempotency_keys": keys,
                "sessions": sessions,
                "action_tokens": tokens,
                "outbox_emails": emails,
            }

        result = await self._tx(work)
        if result and any(result.values()):
            logger.info("janitor purged %s", result)
        return result

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.run_once()
            except Exception:
                logger.exception("janitor round failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self._settings.janitor_interval_seconds)
