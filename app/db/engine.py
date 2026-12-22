from __future__ import annotations

import asyncio
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def connect_args_for(
    *,
    pgbouncer: bool,
    statement_timeout_ms: int = 0,
    lock_timeout_ms: int = 0,
    idle_in_transaction_timeout_ms: int = 0,
    connect_timeout: float = 5.0,
) -> dict[str, Any]:
    """asyncpg connect arguments.

    Timeouts are sent as startup parameters. PgBouncer in transaction mode rejects
    those and breaks named prepared statements, so behind it the statement caches
    are off and the timeouts must be set on the database role instead.
    """
    args: dict[str, Any] = {"timeout": connect_timeout}
    if pgbouncer:
        args.update(
            statement_cache_size=0,
            prepared_statement_cache_size=0,
            prepared_statement_name_func=lambda: f"__asyncpg_{uuid.uuid4().hex}__",
        )
        return args
    args["server_settings"] = {
        "application_name": "slot-booking",
        "statement_timeout": str(statement_timeout_ms),
        "lock_timeout": str(lock_timeout_ms),
        "idle_in_transaction_session_timeout": str(idle_in_transaction_timeout_ms),
    }
    return args


class Database:
    def __init__(
        self,
        url: str,
        *,
        name: str = "primary",
        pool_size: int = 10,
        max_overflow: int = 10,
        pool_timeout: float = 5.0,
        echo: bool = False,
        pgbouncer: bool = False,
        statement_timeout_ms: int = 0,
        lock_timeout_ms: int = 0,
        idle_in_transaction_timeout_ms: int = 0,
    ) -> None:
        self.name = name
        self.engine: AsyncEngine = create_async_engine(
            url,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=pool_timeout,
            pool_pre_ping=True,
            pool_recycle=1800,
            echo=echo,
            connect_args=connect_args_for(
                pgbouncer=pgbouncer,
                statement_timeout_ms=statement_timeout_ms,
                lock_timeout_ms=lock_timeout_ms,
                idle_in_transaction_timeout_ms=idle_in_transaction_timeout_ms,
            ),
        )
        self.session_factory = async_sessionmaker(
            self.engine, expire_on_commit=False, autoflush=False
        )
        self.readonly_session_factory = async_sessionmaker(
            self.engine.execution_options(postgresql_readonly=True),
            expire_on_commit=False,
            autoflush=False,
        )

    async def ping(self, deadline_seconds: float = 2.0) -> bool:
        try:
            async with asyncio.timeout(deadline_seconds), self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception:
            return False
        return True

    def pool_checked_out(self) -> int:
        checked_out = getattr(self.engine.pool, "checkedout", None)
        return int(checked_out()) if callable(checked_out) else 0

    async def dispose(self) -> None:
        await self.engine.dispose()


SessionFactory = async_sessionmaker[AsyncSession]
