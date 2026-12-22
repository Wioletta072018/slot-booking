from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import Awaitable, Callable

from app.core.errors import ServiceUnavailableError
from app.core.mail import Email, Mailer, MailError
from app.core.metrics import EMAILS, OUTBOX_FAILED, OUTBOX_OLDEST_SECONDS, OUTBOX_PENDING
from app.repositories.account import ClaimedEmail
from app.repositories.unit_of_work import TransactionRunner, UnitOfWork

logger = logging.getLogger(__name__)


class OutboxWorker:
    def __init__(
        self,
        tx: TransactionRunner,
        mailer: Mailer,
        *,
        interval: float,
        max_attempts: int,
        batch: int = 20,
        lease_seconds: float = 120,
    ) -> None:
        self._tx = tx
        self._mailer = mailer
        self._interval = interval
        self._max_attempts = max_attempts
        self._batch = batch
        self._lease = lease_seconds
        self._wakeup = asyncio.Event()

    def wake(self) -> None:
        self._wakeup.set()

    async def run_once(self) -> int:
        claimed = await self._tx(
            lambda uow: uow.outbox.claim(limit=self._batch, lease_seconds=self._lease)
        )
        for email in claimed:
            await self._deliver(email)
        state = await self._tx(lambda uow: uow.outbox.state())
        OUTBOX_PENDING.set(state.pending)
        OUTBOX_FAILED.set(state.failed)
        OUTBOX_OLDEST_SECONDS.set(state.oldest_pending_seconds)
        return len(claimed)

    async def _deliver(self, email: ClaimedEmail) -> None:
        try:
            await self._mailer.send(Email(email.recipient, email.subject, email.body))
        except Exception as exc:
            error = str(exc)
            permanent = isinstance(exc, MailError) and exc.permanent
            if not isinstance(exc, MailError):
                logger.exception("mailer error for e-mail %s", email.id)
        else:
            EMAILS.labels("sent").inc()
            await self._record(lambda uow: uow.outbox.mark_sent(email.id))
            return
        if permanent or email.attempts >= self._max_attempts:
            EMAILS.labels("failed").inc()
            logger.error(
                "e-mail %s given up after %d attempts: %s", email.id, email.attempts, error
            )
            await self._record(lambda uow: _failed(uow, email.id, error))
        else:
            EMAILS.labels("retry").inc()
            delay = backoff_seconds(email.attempts)
            logger.warning("e-mail %s failed (%s), retry in %.0fs", email.id, error, delay)
            await self._record(lambda uow: _retry(uow, email.id, delay, error))

    async def _record(self, work: Callable[[UnitOfWork], Awaitable[None]]) -> None:
        """Stores the outcome of a delivery. Tries harder than a request would: if it
        is lost, the e-mail goes out again when its lease ends."""
        for pause in (0.5, 2.0, 5.0, None):
            try:
                await self._tx(work)
                return
            except ServiceUnavailableError:
                if pause is None:
                    raise
                await asyncio.sleep(pause)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self._wakeup.clear()
            try:
                while await self.run_once() == self._batch:
                    pass
            except Exception:
                logger.exception("outbox round failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(_first(stop, self._wakeup), timeout=self._interval)


def backoff_seconds(attempt: int) -> float:
    """1, 2, 4 ... minutes, at most an hour, with jitter."""
    base = min(60.0 * 2.0 ** (attempt - 1), 3600.0)
    jitter: float = random.uniform(0.8, 1.2)  # noqa: S311
    return base * jitter


async def _retry(uow: UnitOfWork, email_id: int, delay: float, error: str) -> None:
    await uow.outbox.mark_retry(email_id, delay_seconds=delay, error=error)


async def _failed(uow: UnitOfWork, email_id: int, error: str) -> None:
    await uow.outbox.mark_failed(email_id, error=error)


async def _first(*events: asyncio.Event) -> None:
    waiters = [asyncio.create_task(event.wait()) for event in events]
    try:
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in waiters:
            waiter.cancel()
