"""Alembic environment.

Two things make this file worth reading:

1. **The URL comes from `Settings`.** One source of truth for the DSN means a
   migration can never run against a different database than the app.
2. **It drives the async engine.** SQLAlchemy's async API cannot be used from
   Alembic's synchronous `run_migrations` directly, so we open an
   `AsyncEngine`, then use `connection.run_sync(...)` to hand a *synchronous*
   connection proxy to Alembic's migration context.

A `--sql` (offline) mode is also supported, which is how you generate a DDL
script for a DBA to review before touching a production database.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context
from app.core.config import get_settings
from app.db.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

settings = get_settings()

# Inject the real DSN. `%` must be escaped because ConfigParser performs
# interpolation on values -- a password containing `%` would otherwise explode.
config.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))

# Autogenerate compares the live database against this metadata.
target_metadata = Base.metadata


def include_object(
    obj: object, name: str | None, type_: str, reflected: bool, compare_to: object
) -> bool:
    """Filter objects out of autogenerate.

    Guards against Alembic proposing `DROP TABLE` for anything the application
    does not own -- extension tables, partitions created by pg_partman, or the
    Celery result tables if someone switches to the database backend.
    """
    unmanaged_prefixes = ("celery_", "pg_", "sql_")
    return not (type_ == "table" and name and name.startswith(unmanaged_prefixes))


def run_migrations_offline() -> None:
    """Emit SQL to stdout without connecting (`alembic upgrade head --sql`)."""
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        include_object=include_object,
        # Wrap the whole script in one transaction so a partial apply is
        # impossible when a DBA runs the generated file.
        transaction_per_migration=False,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Run migrations against an already-open (sync-proxied) connection."""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        # Detect column type and server-default changes, which Alembic ignores
        # by default and which are a common source of drift.
        compare_type=True,
        compare_server_default=True,
        include_object=include_object,
        # One transaction per migration: a failure rolls back only the migration
        # that failed, leaving earlier ones applied and recorded.
        transaction_per_migration=True,
        render_as_batch=False,  # PostgreSQL supports real ALTER TABLE
    )
    with context.begin_transaction():
        # Lock timeout prevents a migration from queueing behind a long-running
        # query and then blocking every subsequent query on the table.
        connection.exec_driver_sql("SET lock_timeout = '10s'")
        connection.exec_driver_sql("SET statement_timeout = '300s'")
        context.run_migrations()


async def run_async_migrations() -> None:
    """Create an async engine and run the migrations through it."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        # NullPool: a migration run is a single short-lived connection. Pooling
        # would keep it open after the process is logically finished.
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
