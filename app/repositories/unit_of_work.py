from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from functools import cached_property

from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import (
    CommitOutcomeUnknownError,
    DependencyUnavailableError,
    PoolExhaustedError,
    QueryTimeoutError,
    ServiceUnavailableError,
)
from app.core.metrics import DB_RETRIES
from app.core.resilience import RetryPolicy
from app.db.cluster import DatabaseCluster, ReadRoute
from app.db.errors import (
    DB_ERRORS,
    QUERY_CANCELED,
    ROLLED_BACK_SQLSTATES,
    is_transient,
    needs_reconnect,
    sqlstate_of,
    translate_integrity_error,
)
from app.repositories.account import ActionTokenRepository, OutboxRepository
from app.repositories.audit import AuditRepository
from app.repositories.bookings import BookingRepository
from app.repositories.idempotency import IdempotencyRepository
from app.repositories.resources import ResourceRepository
from app.repositories.sessions import SessionRepository
from app.repositories.slots import SlotRepository
from app.repositories.stats import StatsRepository
from app.repositories.users import UserRepository

logger = logging.getLogger(__name__)

Hook = Callable[[], Awaitable[None]]


class UnitOfWork:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self._after_commit: list[Hook] = []

    def after_commit(self, hook: Hook) -> None:
        self._after_commit.append(hook)

    async def run_after_commit(self) -> None:
        for hook in self._after_commit:
            try:
                await hook()
            except Exception:  # the commit stands; a failed hook is only logged
                logger.exception("after-commit hook failed")

    @cached_property
    def users(self) -> UserRepository:
        return UserRepository(self.session)

    @cached_property
    def sessions(self) -> SessionRepository:
        return SessionRepository(self.session)

    @cached_property
    def resources(self) -> ResourceRepository:
        return ResourceRepository(self.session)

    @cached_property
    def slots(self) -> SlotRepository:
        return SlotRepository(self.session)

    @cached_property
    def bookings(self) -> BookingRepository:
        return BookingRepository(self.session)

    @cached_property
    def audit(self) -> AuditRepository:
        return AuditRepository(self.session)

    @cached_property
    def idempotency(self) -> IdempotencyRepository:
        return IdempotencyRepository(self.session)

    @cached_property
    def stats(self) -> StatsRepository:
        return StatsRepository(self.session)

    @cached_property
    def tokens(self) -> ActionTokenRepository:
        return ActionTokenRepository(self.session)

    @cached_property
    def outbox(self) -> OutboxRepository:
        return OutboxRepository(self.session)


class TransactionRunner:
    """``await runner(work)`` runs ``work`` in a transaction, retrying transient
    failures with a fresh session each time.

    Reads in ``read-replica`` mode go to a healthy replica or the primary; a failed
    replica read trips that replica and is retried elsewhere. A write whose COMMIT
    was interrupted is not retried: it may have been applied.
    """

    def __init__(
        self,
        cluster: DatabaseCluster,
        policy: RetryPolicy,
        *,
        mode: str = "write",  # "write", "read-primary" or "read-replica"
    ) -> None:
        self._cluster = cluster
        self._policy = policy
        self._mode = mode

    def _route(self) -> ReadRoute:
        if self._mode == "write":
            return ReadRoute(self._cluster.primary.session_factory, None)
        if self._mode == "read-primary":
            return ReadRoute(self._cluster.primary.readonly_session_factory, None)
        return self._cluster.read_route()

    async def __call__[T](self, work: Callable[[UnitOfWork], Awaitable[T]]) -> T:
        attempt = 0
        while True:
            attempt += 1
            route = self._route()
            committing = False
            try:
                async with route.factory() as session:
                    uow = UnitOfWork(session)
                    try:
                        async with session.begin():
                            result = await work(uow)
                            committing = True
                    except DBAPIError as exc:
                        if needs_reconnect(exc):
                            await session.invalidate()
                        raise
            except IntegrityError as exc:
                translated = translate_integrity_error(exc)
                if translated is None:
                    raise
                raise translated from exc
            except PoolTimeoutError as exc:
                raise PoolExhaustedError() from exc
            except DB_ERRORS as exc:
                if sqlstate_of(exc) == QUERY_CANCELED:
                    raise QueryTimeoutError() from exc
                if not is_transient(exc):
                    raise
                if (
                    committing
                    and self._mode == "write"
                    and sqlstate_of(exc) not in ROLLED_BACK_SQLSTATES
                ):
                    logger.error("connection lost during COMMIT, outcome unknown: %s", exc)
                    raise CommitOutcomeUnknownError() from exc
                self._cluster.report_failure(route)
                delay = self._policy.next_delay(attempt)
                reason = sqlstate_of(exc) or type(exc).__name__
                if delay is None:
                    logger.warning("transient DB error (%s), giving up after %d", reason, attempt)
                    if sqlstate_of(exc) in {"40001", "40P01", "55P03"}:
                        raise ServiceUnavailableError() from exc
                    raise DependencyUnavailableError() from exc
                DB_RETRIES.labels(reason).inc()
                logger.info("transient DB error (%s), retry %d in %.3fs", reason, attempt, delay)
                await asyncio.sleep(delay)
                continue
            await uow.run_after_commit()
            return result
