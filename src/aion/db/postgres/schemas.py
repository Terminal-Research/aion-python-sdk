"""Creating a deployment's schemas and taking turns at migrating them.

Each set of the SDK's tables - its own, LangGraph's, ADK's - is migrated by
whichever server or ``aion db migrate`` gets there first, under an advisory
lock of that set's schema (:class:`AdvisoryLock`). The lock of a schema without
a prefix is the single key it always was, so an older SDK release and this one
still take turns on it; a prefixed schema's lock is a class and a hash of its
name, so deployments with different prefixes migrate side by side and the
replicas of one deployment take turns.

A schema is created only where it is missing (:func:`ensure_schema`): a
database user that owns the schemas an administrator made for it needs no
right to create schemas in the database.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from psycopg import AsyncConnection
from psycopg import errors as pg_errors
from sqlalchemy import Connection, exc as sa_exc, text
from sqlalchemy.ext.asyncio import AsyncConnection as SAAsyncConnection

from aion.core.exceptions import AionError
from aion.db.postgres.constants import (
    ADK_SCHEMA,
    ADK_SETUP_LOCK_KEY,
    AION_SCHEMA,
    LANGGRAPH_SCHEMA,
    LANGGRAPH_SETUP_LOCK_KEY,
    MIGRATION_ADVISORY_LOCK_KEY,
)
from aion.db.postgres.errors import DatabasePermissionError
from aion.db.schema_names import quote_identifier

__all__ = [
    "ADK_SETUP_LOCK",
    "AdvisoryLock",
    "LANGGRAPH_SETUP_LOCK",
    "MIGRATION_LOCK",
    "SchemaLock",
    "SchemaOperationError",
    "SchemaPermissionError",
    "SchemaUnavailableError",
    "ensure_schema",
    "ensure_schema_async",
    "ensure_schema_sync",
    "schema_exists",
    "schema_operation",
    "stable_int4",
]


def stable_int4(value: str) -> int:
    """A 32-bit signed integer of ``value``, the same in every process: the first 4 bytes of its SHA-256."""
    return int.from_bytes(hashlib.sha256(value.encode()).digest()[:4], "big", signed=True)


@dataclass(frozen=True)
class AdvisoryLock:
    """One PostgreSQL advisory lock: a single ``bigint`` key, or a pair of ``integer`` keys.

    PostgreSQL keeps the two forms apart, so a pair never takes the lock of a
    single key. :meth:`psycopg` and :meth:`sqlalchemy` give the call for either
    driver's placeholders.

    Attributes:
        keys: One key, or the class and the key of a pair.
    """

    keys: tuple[int, ...]

    def psycopg(self, function: str) -> tuple[str, tuple[int, ...]]:
        """``SELECT function(...)`` with psycopg placeholders, and its parameters."""
        if len(self.keys) == 1:
            return f"SELECT {function}(%s::bigint)", self.keys
        return f"SELECT {function}(%s::integer, %s::integer)", self.keys

    def sqlalchemy(self, function: str) -> tuple[str, dict[str, int]]:
        """``SELECT function(...)`` with SQLAlchemy ``text`` placeholders, and its parameters."""
        if len(self.keys) == 1:
            return f"SELECT {function}(CAST(:lock_key AS BIGINT))", {"lock_key": self.keys[0]}
        return (
            f"SELECT {function}(CAST(:lock_class AS INTEGER), CAST(:lock_key AS INTEGER))",
            {"lock_class": self.keys[0], "lock_key": self.keys[1]},
        )


@dataclass(frozen=True)
class SchemaLock:
    """The lock one set of tables is migrated under, for any of its schemas.

    Attributes:
        schema: The schema's name without a prefix.
        key: The single key of that schema, the lock every SDK release takes for it.
        lock_class: The class of the pair a prefixed schema's lock is.
    """

    schema: str
    key: int
    lock_class: int

    def of(self, schema: str) -> AdvisoryLock:
        """The lock of ``schema``: the single key without a prefix, else the class and a hash of the name.

        The hash is of the name as it is, case included; two prefixes whose
        hashes meet share a lock and only take turns.
        """
        if schema == self.schema:
            return AdvisoryLock((self.key,))
        return AdvisoryLock((self.lock_class, stable_int4(schema)))


MIGRATION_LOCK = SchemaLock(AION_SCHEMA, MIGRATION_ADVISORY_LOCK_KEY, 738_219_461)
"""The SDK's migrations and explicit permission diagnostics."""

LANGGRAPH_SETUP_LOCK = SchemaLock(LANGGRAPH_SCHEMA, LANGGRAPH_SETUP_LOCK_KEY, 738_219_462)
"""LangGraph's checkpoint and store migrations."""

ADK_SETUP_LOCK = SchemaLock(ADK_SCHEMA, ADK_SETUP_LOCK_KEY, 738_219_463)
"""google-adk's session tables and the SDK's ADK tables."""


class SchemaPermissionError(DatabasePermissionError):
    """PostgreSQL denied an operation needed to check or migrate a schema."""


class SchemaOperationError(AionError, RuntimeError):
    """A database operation failed while preparing a schema."""


@contextmanager
def schema_operation(schema: str, operation: str) -> Iterator[None]:
    """Report a failed database operation without exposing SQL, parameters or driver text.

    Args:
        schema: The schema being prepared.
        operation: The step being performed, also used when the driver supplies no SQL.
    """
    try:
        yield
    except (sa_exc.DBAPIError, pg_errors.Error) as error:
        driver = error
        if isinstance(error, sa_exc.DBAPIError):
            driver = error.orig
            # Only report known verbs. Even the first line of SQL can carry data.
            statement = (error.statement or "").lstrip()[:32].upper()
            operation = next((verb for verb in _OPERATIONS if statement.startswith(verb + " ")), operation)
        target = f"{operation} in schema {quote_identifier(schema)}"
        if isinstance(driver, pg_errors.InsufficientPrivilege):
            raise SchemaPermissionError(f"Permission denied for {target}.") from None
        raise SchemaOperationError(f"PostgreSQL failed during {target} ({type(driver).__name__}).") from None


_OPERATIONS = (
    "CREATE TABLE", "CREATE INDEX", "CREATE UNIQUE INDEX", "ALTER TABLE", "DROP TABLE", "DROP INDEX",
    "SELECT", "INSERT", "UPDATE", "DELETE",
)


class SchemaUnavailableError(SchemaPermissionError):
    """A schema the SDK needs does not exist, and the database user may not create it."""

    def __init__(self, schema: str, user: str) -> None:
        quoted = quote_identifier(schema)
        super().__init__(
            f"Schema {quoted} does not exist and user {user} cannot create it. "
            f"Ask an administrator to run CREATE SCHEMA {quoted} AUTHORIZATION {quote_identifier(user)}"
        )
        self.schema = schema
        self.user = user


_EXISTS = "SELECT 1 FROM pg_namespace WHERE nspname = "
_CREATE = "CREATE SCHEMA IF NOT EXISTS "


async def schema_exists(conn: AsyncConnection[Any], schema: str) -> bool:
    """Whether ``schema`` exists. ``pg_namespace`` is readable by every database user."""
    cursor = await conn.execute(_EXISTS + "%s", (schema,))
    return await cursor.fetchone() is not None


async def ensure_schema(conn: AsyncConnection[Any], schema: str) -> None:
    """Create ``schema`` on a psycopg connection unless it exists.

    Run it under the lock of the tables going into the schema: two sessions
    creating one schema at once collide on ``pg_namespace``.

    Raises:
        SchemaUnavailableError: The schema is missing and the user may not create it.
    """
    if await schema_exists(conn, schema):
        return
    cursor = await conn.execute("SELECT current_user")
    (user,) = await cursor.fetchone()
    try:
        await conn.execute(_CREATE + quote_identifier(schema))
    except pg_errors.InsufficientPrivilege:
        raise SchemaUnavailableError(schema, user) from None


def ensure_schema_sync(connection: Connection, schema: str) -> None:
    """:func:`ensure_schema` on a synchronous SQLAlchemy connection."""
    if connection.execute(text(_EXISTS + ":schema"), {"schema": schema}).first() is not None:
        return
    user = connection.execute(text("SELECT current_user")).scalar_one()
    try:
        connection.execute(text(_CREATE + quote_identifier(schema)))
    except sa_exc.ProgrammingError as error:
        if isinstance(error.orig, pg_errors.InsufficientPrivilege):
            raise SchemaUnavailableError(schema, user) from None
        raise


async def ensure_schema_async(connection: SAAsyncConnection, schema: str) -> None:
    """:func:`ensure_schema` on an asynchronous SQLAlchemy connection."""
    if (await connection.execute(text(_EXISTS + ":schema"), {"schema": schema})).first() is not None:
        return
    user = (await connection.execute(text("SELECT current_user"))).scalar_one()
    try:
        await connection.execute(text(_CREATE + quote_identifier(schema)))
    except sa_exc.ProgrammingError as error:
        if isinstance(error.orig, pg_errors.InsufficientPrivilege):
            raise SchemaUnavailableError(schema, user) from None
        raise
