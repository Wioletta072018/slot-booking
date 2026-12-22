from __future__ import annotations

import asyncio
import logging
from logging.config import fileConfig

from alembic import context
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

import app.models  # noqa: F401  (register models on the metadata)
from app.core.config import get_settings, normalize_database_url
from app.db.base import Base
from app.db.engine import connect_args_for

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata

MIGRATIONS_LOCK_KEY = 7_281_903_441
logger = logging.getLogger("alembic.env")


def get_url() -> str:
    url = config.attributes.get("database_url") or get_settings().effective_migrations_url
    return normalize_database_url(url)


def run_migrations_offline() -> None:
    """``alembic upgrade head --sql``: emit SQL without a DB connection."""
    context.configure(
        url=get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def unknown_revision(connection: Connection) -> str | None:
    """A revision in the database that this code does not have."""
    if not connection.execute(text("SELECT to_regclass('alembic_version') IS NOT NULL")).scalar():
        return None
    script = ScriptDirectory.from_config(config)
    for revision in connection.execute(text("SELECT version_num FROM alembic_version")).scalars():
        try:
            script.get_revision(revision)
        except CommandError:
            return str(revision)
    return None


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATIONS_LOCK_KEY})
        if revision := unknown_revision(connection):
            logger.warning(
                "the database is at revision %s, which this code does not know: a newer "
                "release migrated it (rollback?). Leaving the schema as it is.",
                revision,
            )
            return
        # A DDL statement waiting for a lock blocks all later queries on that table:
        # fail the migration instead of stalling traffic.
        connection.execute(text("SET LOCAL lock_timeout = '10s'"))
        context.run_migrations()


async def run_async_migrations() -> None:
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = get_url()
    engine = async_engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=connect_args_for(pgbouncer=get_settings().db_pgbouncer),
    )
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
