"""Alembic migration environment (async).

- The database URL comes from the engine's ``Settings`` (DATABASE_URL), never from alembic.ini.
- ``render_as_batch=True`` lets future migrations ALTER tables on SQLite, which cannot alter
  most things in place (Alembic copies the table instead).
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import load_settings
from app.db import models  # noqa: F401 - imported so every table is registered on Base.metadata
from app.db.base import Base
from app.db.session import ensure_sqlite_dir

config = context.config

# Tests set configure_logger=False so Alembic does not replace pytest's log handlers.
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata

# Fresh settings (not the cached ones) so a changed DATABASE_URL is always picked up. A bad
# value stops with a short "Invalid setting(s)" message instead of a long traceback.
DATABASE_URL = load_settings().database_url


def run_migrations_offline() -> None:
    """``alembic upgrade head --sql``: print the SQL instead of running it."""
    context.configure(
        url=DATABASE_URL,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    ensure_sqlite_dir(DATABASE_URL)
    # NullPool: a migration run is short-lived; do not keep connections around afterwards.
    # hide_parameters: keep the values of failed statements out of error messages (as in
    # app.db.session.make_engine).
    engine = create_async_engine(DATABASE_URL, poolclass=NullPool, hide_parameters=True)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
