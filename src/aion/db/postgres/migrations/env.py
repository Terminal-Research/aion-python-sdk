"""Alembic environment for database migrations."""

from __future__ import annotations
import logging
import time

from pathlib import Path

from alembic import context
from alembic.config import Config
from sqlalchemy import Connection, create_engine, Engine, text

logger = logging.getLogger(__name__)

from aion.db.settings import db_settings
from aion.db.postgres.utils import convert_pg_url
from aion.db.postgres.schemas import MIGRATION_LOCK, AdvisoryLock, SchemaOperationError, ensure_schema_sync
from aion.db.schema_names import quote_identifier, sdk_schema, search_path_option

# ``alembic.context`` exposes ``config`` only when executed via Alembic's
# command line utilities. When this module is imported directly (e.g. during
# server startup), the attribute is missing. Create a basic ``Config`` object in
# that case so that configuration options can still be set.
if not hasattr(context, "config"):
    context.config = Config()  # type: ignore[attr-defined]

config = context.config

# Allow running migrations without an alembic.ini
script_location = Path(__file__).parent
config.set_main_option("script_location", str(script_location))

config.set_main_option(
    "sqlalchemy.url",
    (convert_pg_url(db_settings.pg_url, driver="psycopg") or ""))


def _get_engine() -> "Engine":
    """Return a SQLAlchemy engine for the configured database."""
    if not db_settings.pg_url:
        raise RuntimeError("No database configured")

    url = convert_pg_url(db_settings.pg_url, driver="psycopg")
    config.set_main_option("sqlalchemy.url", url)
    return create_engine(url, connect_args={"options": search_path_option(sdk_schema())})


def _log_revision_start(
        context: "MigrationContext", revision: object, directives: list
) -> None:
    """Log which migration is about to run."""
    path = getattr(revision, "path", str(revision))
    logger.debug("Running migration %s", path)


def _log_revision_end(
        ctx: "MigrationContext", step: "MigrationInfo", heads: list, run_args: dict
) -> None:
    """Log that a migration finished successfully."""
    logger.debug("Completed migration %s", step.up_revision_id)


def _acquire_migration_lock(connection: Connection, lock: AdvisoryLock, schema: str) -> None:
    """Wait for this schema without holding up other deployments' concurrent index builds."""
    query, params = lock.sqlalchemy("pg_try_advisory_lock")
    attempt = text(query)
    started = time.monotonic()
    if connection.execute(attempt, params).scalar_one():
        return

    # Polling splits the wait across statements. Preserve the time limits
    # PostgreSQL applies to one blocking call (milliseconds, zero disables).
    timeout_ms = connection.execute(
        text("SELECT min(nullif(setting::bigint, 0)) FROM pg_settings "
             "WHERE name IN ('lock_timeout', 'statement_timeout')")
    ).scalar_one()
    deadline = started + timeout_ms / 1000 if timeout_ms else float("inf")
    logger.info("Waiting for the SDK migration lock")
    while True:
        # Release the snapshot before sleeping. A blocked SELECT can stall
        # LangGraph's CREATE INDEX CONCURRENTLY even in a different schema.
        connection.rollback()
        time.sleep(max(0, min(0.1, deadline - time.monotonic())))
        if time.monotonic() >= deadline:
            raise SchemaOperationError(f"Timed out waiting for the SDK migration lock in {quote_identifier(schema)}.")
        if connection.execute(attempt, params).scalar_one():
            return


def run_migrations() -> None:
    """Run Alembic migrations in the deployment's SDK schema, under that schema's lock."""
    engine = _get_engine()
    schema = sdk_schema()
    lock = MIGRATION_LOCK.of(schema)
    unlock_sql, unlock_params = lock.sqlalchemy("pg_advisory_unlock")

    try:
        with engine.connect() as connection:
            # The session lock covers schema creation and Alembic's transaction.
            _acquire_migration_lock(connection, lock, schema)
            try:
                ensure_schema_sync(connection, schema)
                connection.execute(text(f"SET search_path TO {quote_identifier(schema)}"))
                connection.commit()
                context.configure(
                    connection=connection,
                    process_revision_directives=_log_revision_start,
                    on_version_apply=_log_revision_end,
                )
                with context.begin_transaction():
                    context.run_migrations()
            finally:
                # The lock is session-scoped, so it outlives this call unless
                # unlocked explicitly: the connection returns to the engine's
                # pool rather than closing, and the session - and its lock -
                # lives on until the pool eventually garbage-collects it. A
                # second runner would then queue behind a lock nothing is
                # going to release in any bounded time. A failed statement
                # leaves its transaction aborted, which refuses the unlock
                # until it is rolled back; a finished migration left nothing
                # to roll back.
                connection.rollback()
                connection.execute(text(unlock_sql), unlock_params)
                connection.commit()
    finally:
        # Belt and suspenders: dispose the pool so no connection carrying a
        # (theoretically already-released) session lock survives this call.
        engine.dispose()


def run_offline_migrations() -> None:
    """Run migrations in offline mode."""

    url = convert_pg_url(db_settings.pg_url, driver="psycopg") or ""
    context.configure(
        url=url,
        process_revision_directives=_log_revision_start,
        on_version_apply=_log_revision_end,
    )
    with context.begin_transaction():
        context.run_migrations()


# When executed via Alembic's command helpers, ``context.config`` will include
# ``cmd_opts``. Only in that case should this module trigger migrations
# automatically. Importing this module (e.g. during application startup) should
# not run migrations on import.
if getattr(config, "cmd_opts", None):  # pragma: no cover - CLI invocation
    if context.is_offline_mode():
        run_offline_migrations()
    else:
        run_migrations()
