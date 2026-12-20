"""Alembic migration utilities for the Aion server."""

import asyncio
import logging
from types import SimpleNamespace

from alembic import command

from aion.db.postgres.schemas import schema_operation
from aion.db.schema_names import sdk_schema

from .env import config
from .status import SchemaState, check_sdk_schema
from .utils import log_migrations

logger = logging.getLogger(__name__)


async def upgrade_to_head() -> None:
    """Upgrade the SDK's tables to the newest revision this SDK version knows.

    A current revision needs only the read-only check. Otherwise the
    session lock in ``env.run_migrations`` covers both the creation of a
    missing schema and Alembic's transaction. PostgreSQL checks each
    operation as it runs.

    A database migrated by a newer SDK version is at a revision this one does
    not know. It is left as it is, with a warning: migrations only add, so the
    older code runs on the newer schema.

    Raises:
        PermissionError: PostgreSQL denied a required schema operation.
        RuntimeError: A database operation failed.
    """
    status = await check_sdk_schema()
    if status.state is SchemaState.CURRENT:
        return
    if status.state is SchemaState.AHEAD:
        logger.warning(
            "The database is newer than this SDK version (%s); its migrations are skipped",
            status.detail,
        )
        return
    log_migrations()

    logger.debug("Starting database migrations to head")
    # env.py uses cmd_opts to distinguish an upgrade from an ordinary import.
    if not getattr(config, "cmd_opts", None):
        config.cmd_opts = SimpleNamespace()
    with schema_operation(sdk_schema(), "SDK migration"):
        await asyncio.to_thread(command.upgrade, config, "head")
