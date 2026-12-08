"""PostgreSQL checkpointer backend."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, Optional

from psycopg import AsyncConnection, AsyncCursor, sql
from psycopg.pq import TransactionStatus
from psycopg_pool import AsyncConnectionPool

from aion.db.postgres.migrations import SchemaCheck, SchemaState
from aion.db.postgres.schemas import LANGGRAPH_SETUP_LOCK, AdvisoryLock, ensure_schema
from aion.db.schema_names import langgraph_schema, qualified, sdk_schema
from aion.core.db import DbManagerProtocol
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from ..files import LinkedFilesSaver
from .base import CheckpointerBackend

# Every server of an agent may run the checkpoint migrations on start, and in
# cluster mode they share one database. The setup checks for its schema and
# tables and then creates them, so servers starting together against a fresh
# database would all create, and all but one would fail on PostgreSQL's catalog
# constraints. They take turns under a session-level advisory lock of the
# LangGraph schema (``LANGGRAPH_SETUP_LOCK``), distinct from the SDK migration
# lock so neither setup waits on the other. Without a schema prefix it is the
# single key ``LANGGRAPH_SETUP_LOCK_KEY``; a prefixed schema's lock is a pair
# derived from its name, so deployments with different prefixes set up their
# tables side by side.
#
# How often a server waiting for that lock asks for it again. The lock is
# polled rather than waited for: LangGraph's migrations build indexes
# CONCURRENTLY, which waits for every open transaction, and a statement blocked
# in pg_advisory_lock is one - the holder and the waiter would deadlock.
CHECKPOINT_SETUP_LOCK_POLL_SECONDS = 0.1


async def run_under_setup_lock(
    conn: AsyncConnection[Any], schema: str, setup: Callable[[], Awaitable[None]]
) -> None:
    """Run ``setup`` on ``conn`` while holding the setup lock of the LangGraph ``schema``.

    The setups of LangGraph's tables - the checkpoints and the store - take
    the same lock, so servers that start together against one database run
    them one after another. ``conn`` is an autocommit connection: the lock is
    taken for its session and released when ``setup`` ends, however it ends.
    """
    lock = LANGGRAPH_SETUP_LOCK.of(schema)
    while not await _try_setup_lock(conn, lock):
        await asyncio.sleep(CHECKPOINT_SETUP_LOCK_POLL_SECONDS)
    try:
        await setup()
    finally:
        # A session-level lock survives a rolled-back transaction, and an
        # aborted one would refuse the unlock, so roll back first.
        if conn.info.transaction_status == TransactionStatus.INERROR:
            await conn.rollback()
        await conn.execute(*lock.psycopg("pg_advisory_unlock"))


async def _try_setup_lock(conn: AsyncConnection[Any], lock: AdvisoryLock) -> bool:
    """Take the setup lock if no other session holds it, without waiting."""
    cursor = await conn.execute(*lock.psycopg("pg_try_advisory_lock"))
    row = await cursor.fetchone()
    return bool(row and row[0])


class AionAsyncPostgresSaver(LinkedFilesSaver, AsyncPostgresSaver):
    """AsyncPostgresSaver that routes all queries to a dedicated PostgreSQL schema.

    Extends AsyncPostgresSaver to support schema isolation by setting search_path
    on each connection before executing queries and restoring it afterwards.
    This allows sharing a single connection pool across multiple schemas without
    creating additional connections. A file a message of the state carries
    inline is saved as a link to the stored file (``LinkedFilesSaver``).

    Attributes:
        _schema: Target schema for LangGraph checkpoint tables.
        _restore_schema: Schema to restore after each operation (typically the default app schema).
    """

    def __init__(self, conn, schema: Optional[str] = None, restore_schema: Optional[str] = None, **kwargs):
        """Route the saver's queries to ``schema``, restoring ``restore_schema`` after each.

        Args:
            conn: A connection or the application's pool.
            schema: The LangGraph schema; None for the deployment's.
            restore_schema: The pool's own schema; None for the deployment's SDK schema.
        """
        super().__init__(conn, **kwargs)
        self._schema = schema if schema is not None else langgraph_schema()
        self._restore_schema = restore_schema if restore_schema is not None else sdk_schema()

    @staticmethod
    async def _set_search_path(conn: AsyncConnection[Any] | AsyncCursor[Any], schema: str) -> None:
        """Set PostgreSQL search_path to the given schema on the connection or cursor."""
        await conn.execute(sql.SQL("SET search_path = {}").format(sql.Identifier(schema)))

    async def setup(self) -> None:
        """Create the target schema if not exists and run LangGraph migrations.

        Checks out a dedicated connection from the pool with autocommit enabled,
        required by CREATE INDEX CONCURRENTLY used in LangGraph migrations.
        The whole setup runs under the setup lock of the schema, so servers
        that start together against one database run it one after another.
        The schema is created only when it is missing, so a database user
        that owns the schema made for it needs no right to create schemas.
        """
        if isinstance(self.conn, AsyncConnectionPool):
            async with self.conn.connection() as conn:
                await conn.set_autocommit(True)
                await self._locked_setup(conn)
        else:
            await self._locked_setup(self.conn)

    async def _locked_setup(self, conn: AsyncConnection[Any]) -> None:
        """Run the schema and table setup on ``conn`` while holding the setup lock."""

        async def setup() -> None:
            await ensure_schema(conn, self._schema)
            await self._set_search_path(conn, self._schema)
            await AsyncPostgresSaver(conn=conn).setup()

        await run_under_setup_lock(conn, self._schema, setup)

    @asynccontextmanager
    async def _cursor(self, *, pipeline: bool = False):
        """Yield a cursor scoped to the target schema.

        Sets search_path to the target schema before yielding and restores
        the original schema in a finally block to ensure the connection
        is returned to the pool in a clean state.
        """
        async with super()._cursor(pipeline=pipeline) as cur:
            await self._set_search_path(cur, self._schema)
            try:
                yield cur
            finally:
                await self._set_search_path(cur, self._restore_schema)


CHECKPOINT_SCHEMA_NAME = "LangGraph checkpoint tables"


async def migrate_checkpoint_tables(db_manager: DbManagerProtocol) -> None:
    """Create the deployment's checkpoint schema if missing and run LangGraph's checkpoint migrations in it."""
    checkpointer = AionAsyncPostgresSaver(conn=db_manager.get_pool())
    await checkpointer.setup()


async def check_checkpoint_tables(db_manager: DbManagerProtocol) -> SchemaCheck:
    """Compare the applied checkpoint migrations with the installed LangGraph's.

    LangGraph records each migration it applies as a row of
    ``checkpoint_migrations``; ``AsyncPostgresSaver.MIGRATIONS`` is the list
    the installed version knows. Read-only.
    """
    latest = len(AsyncPostgresSaver.MIGRATIONS) - 1
    schema = langgraph_schema()
    async with db_manager.get_pool().connection() as conn:
        cursor = await conn.execute(
            "SELECT to_regclass(%s)", (qualified(schema, "checkpoint_migrations"),)
        )
        row = await cursor.fetchone()
        if row is None or row[0] is None:
            return SchemaCheck(CHECKPOINT_SCHEMA_NAME, SchemaState.BEHIND, "not migrated")
        cursor = await conn.execute(
            sql.SQL("SELECT max(v) FROM {}.checkpoint_migrations").format(sql.Identifier(schema))
        )
        row = await cursor.fetchone()
    applied = -1 if row is None or row[0] is None else row[0]
    detail = f"migration {applied} applied; the installed LangGraph's newest is {latest}"
    if applied > latest:
        return SchemaCheck(CHECKPOINT_SCHEMA_NAME, SchemaState.AHEAD, detail)
    if applied < latest:
        return SchemaCheck(CHECKPOINT_SCHEMA_NAME, SchemaState.BEHIND, detail)
    return SchemaCheck(CHECKPOINT_SCHEMA_NAME, SchemaState.CURRENT, detail)


class PostgresBackend(CheckpointerBackend):
    """PostgreSQL checkpointer backend using a shared connection pool.

    Creates an AionAsyncPostgresSaver scoped to the deployment's LangGraph
    schema (``aion.db.schema_names.langgraph_schema``), reusing the application's existing connection pool
    without allocating additional connections. Its tables come from the
    database migrations (``migrate_checkpoint_tables``), not from here.

    Attributes:
        _db_manager: Database manager providing the shared connection pool.
    """

    def __init__(self, db_manager: DbManagerProtocol):
        self._db_manager = db_manager

    def is_available(self) -> bool:
        """Return True if the database manager is initialized and the pool is ready."""
        return self._db_manager is not None and self._db_manager.is_initialized

    async def create(self) -> AionAsyncPostgresSaver:
        """Return an AionAsyncPostgresSaver bound to the shared pool.

        Returns:
            AionAsyncPostgresSaver instance bound to the shared pool.

        Raises:
            Exception: Propagated from pool acquisition. A configured
                PostgreSQL that fails here must stop startup rather than
                silently degrade to an in-memory store.
        """
        return AionAsyncPostgresSaver(conn=self._db_manager.get_pool())


__all__ = [
    "PostgresBackend",
    "check_checkpoint_tables",
    "migrate_checkpoint_tables",
    "run_under_setup_lock",
]
