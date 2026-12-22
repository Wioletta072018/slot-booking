from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.asyncio.sentinel import Sentinel
from redis.backoff import NoBackoff

from app.core import passwords
from app.core.cache import Cache, RedisGateway
from app.core.config import Settings
from app.core.crypto import SecretBox
from app.core.mail import LogMailer, Mailer, SmtpMailer
from app.core.ratelimit import LoginGuard, RateLimiter
from app.core.resilience import CircuitBreaker, RetryPolicy, watch_event_loop
from app.core.tokens import KeyRing, TokenCodec
from app.db.cluster import DatabaseCluster
from app.db.engine import Database
from app.repositories.unit_of_work import TransactionRunner
from app.services.account import AccountService
from app.services.admin import AdminService
from app.services.auth import AuthService
from app.services.bookings import BookingService
from app.services.catalog import CatalogService
from app.services.emails import Emails
from app.services.maintenance import Janitor
from app.services.outbox import OutboxWorker

logger = logging.getLogger(__name__)


def build_database(settings: Settings) -> DatabaseCluster:
    def make(url: str, name: str) -> Database:
        return Database(
            url,
            name=name,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_timeout=settings.db_pool_timeout_seconds,
            echo=settings.db_echo,
            pgbouncer=settings.db_pgbouncer,
            statement_timeout_ms=settings.db_statement_timeout_ms,
            lock_timeout_ms=settings.db_lock_timeout_ms,
            idle_in_transaction_timeout_ms=settings.db_idle_in_transaction_timeout_ms,
        )

    return DatabaseCluster(
        make(settings.database_url, "primary"),
        [make(url, f"replica-{i}") for i, url in enumerate(settings.database_replica_urls)],
        max_lag=settings.replica_max_lag_seconds,
        check_interval=settings.replica_check_interval_seconds,
    )


def build_redis(settings: Settings) -> Redis:
    # One immediate retry replaces a stale pooled connection. redis-py's default
    # (several retries with backoff) would stall every request during an outage
    # until the circuit breaker opens.
    timeout = settings.redis_timeout_seconds
    password = settings.redis_password.get_secret_value() if settings.redis_password else None
    if settings.redis_sentinels:
        sentinels = [_host_port(item) for item in settings.redis_sentinels.split(",")]
        sentinel = Sentinel(
            sentinels,
            sentinel_kwargs={"socket_timeout": timeout, "password": password},
            password=password,
            socket_timeout=timeout,
            socket_connect_timeout=timeout,
            health_check_interval=30,
            retry=Retry(NoBackoff(), retries=1),
        )
        client: Redis = sentinel.master_for(settings.redis_sentinel_service)
        return client
    return Redis.from_url(
        settings.redis_url,
        password=password,
        socket_timeout=timeout,
        socket_connect_timeout=timeout,
        health_check_interval=30,
        retry=Retry(NoBackoff(), retries=1),
    )


def build_mailer(settings: Settings) -> Mailer:
    if not settings.smtp_host:
        return LogMailer(include_body=not settings.is_production)
    return SmtpMailer(
        host=settings.smtp_host,
        port=settings.smtp_port,
        sender=settings.mail_from,
        username=settings.smtp_username,
        password=settings.smtp_password.get_secret_value() if settings.smtp_password else None,
        security=settings.smtp_security,
        timeout=settings.smtp_timeout_seconds,
    )


def _host_port(item: str) -> tuple[str, int]:
    host, _, port = item.strip().rpartition(":")
    return host, int(port)


@dataclass
class Container:
    settings: Settings
    db: DatabaseCluster
    redis: Redis
    mailer: Mailer
    owns_db: bool = True
    owns_redis: bool = True
    database_seen: bool = False
    _tasks: list[asyncio.Task[None]] = field(default_factory=list)
    _stop: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        s = self.settings
        self.redis_breaker = CircuitBreaker(
            "redis",
            failure_threshold=s.redis_breaker_failures,
            reset_timeout=s.redis_breaker_reset_seconds,
        )
        gateway = RedisGateway(self.redis, self.redis_breaker)
        # The cache hold must outlast the largest replica lag that is still served.
        hold_ms = (
            int((s.replica_max_lag_seconds + s.replica_check_interval_seconds) * 1000)
            if self.db.has_replicas
            else 0
        )
        self.cache = Cache(
            gateway, prefix=s.cache_prefix, default_ttl=s.cache_ttl_seconds, hold_ms=hold_ms
        )
        self.limiter = RateLimiter(gateway, prefix=s.cache_prefix, enabled=s.rate_limit_enabled)
        self.login_guard = LoginGuard(
            self.limiter, max_failures=s.login_max_failures, window_seconds=s.login_lockout_seconds
        )
        self.keys = KeyRing.from_settings(s)
        self.tokens = TokenCodec(self.keys, s)

        passwords.configure(
            concurrency=s.password_hash_concurrency,
            max_wait_seconds=s.password_hash_max_wait_seconds,
        )
        policy = RetryPolicy(s.db_retry_attempts)
        writes = self.writes = TransactionRunner(self.db, policy, mode="write")
        primary_reads = TransactionRunner(self.db, policy, mode="read-primary")
        replica_reads = TransactionRunner(self.db, policy, mode="read-replica")

        self.box = SecretBox(
            s.data_encryption_key.get_secret_value(),
            [key.get_secret_value() for key in s.data_encryption_old_keys],
        )
        self.outbox = OutboxWorker(
            writes,
            self.mailer,
            interval=s.outbox_interval_seconds,
            max_attempts=s.outbox_max_attempts,
        )
        emails = Emails(s, self.outbox.wake)
        self.account = AccountService(
            tx=writes,
            reads=primary_reads,
            emails=emails,
            limiter=self.limiter,
            guard=self.login_guard,
            cache=self.cache,
            settings=s,
        )
        self.auth = AuthService(
            tx=writes,
            reads=primary_reads,
            codec=self.tokens,
            guard=self.login_guard,
            box=self.box,
            settings=s,
            on_registered=self.account.issue_verification,
        )
        self.catalog = CatalogService(
            tx=writes, reads=replica_reads, fresh_reads=primary_reads, cache=self.cache
        )
        self.bookings = BookingService(tx=writes, reads=primary_reads, cache=self.cache)
        self.admin = AdminService(tx=writes, reads=primary_reads, cache=self.cache)
        self.janitor = Janitor(writes, s)

    @classmethod
    def create(
        cls,
        settings: Settings,
        *,
        database: DatabaseCluster | Database | None = None,
        redis: Redis | None = None,
        mailer: Mailer | None = None,
    ) -> Container:
        """A database or Redis passed in (tests) is not closed by the container."""
        if isinstance(database, Database):
            database = DatabaseCluster(database)
        return cls(
            settings=settings,
            db=database or build_database(settings),
            redis=redis if redis is not None else build_redis(settings),
            mailer=mailer or build_mailer(settings),
            owns_db=database is None,
            owns_redis=redis is None,
        )

    async def start(self) -> None:
        s = self.settings
        if s.first_admin_email and s.first_admin_password:
            try:
                await self.auth.ensure_admin(
                    s.first_admin_email,
                    s.first_admin_password.get_secret_value(),
                    s.first_admin_totp_secret.get_secret_value()
                    if s.first_admin_totp_secret
                    else None,
                )
            except Exception:
                # Readiness stays 503 until the database is reachable; the next
                # start retries the bootstrap.
                logger.exception("admin bootstrap failed, continuing")
        if self.db.has_replicas:
            await self.db.check_replicas()
            self._spawn(self.db.monitor(self._stop))
        if s.janitor_enabled:
            self._spawn(self.janitor.run(self._stop))
        if s.outbox_worker_enabled:
            self._spawn(self.outbox.run(self._stop))
        self._spawn(watch_event_loop(self._stop))

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        self._tasks.append(asyncio.create_task(coro))

    async def stop(self) -> None:
        self._stop.set()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=5)
        if self.owns_redis:
            await self.redis.aclose()
        if self.owns_db:
            await self.db.dispose()
