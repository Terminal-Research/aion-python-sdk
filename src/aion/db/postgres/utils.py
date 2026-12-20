"""Database utility functions."""

from __future__ import annotations
import logging

import uuid
from typing import Literal, Optional

import psycopg

from aion.db.postgres.schemas import MIGRATION_LOCK, schema_exists
from aion.db.schema_names import qualified, quote_identifier, sdk_schema

logger = logging.getLogger(__name__)

__all__ = [
    "connection_error",
    "connection_location",
    "convert_pg_url",
    "verify_connection",
    "validate_permissions",
]


def convert_pg_url(
    url: Optional["str"] = None,
    driver: Literal["psycopg", "psycopg2", "asyncpg"] | None = None,
) -> str:
    """Convert PostgreSQL connection URL to the format required by specific drivers.

    This function handles URL conversion between different PostgreSQL driver formats:
    - psycopg: Uses postgresql+psycopg:// prefix (SQLAlchemy with psycopg3)
    - psycopg2: Uses postgresql+psycopg2:// prefix (SQLAlchemy with psycopg2)
    - asyncpg: Uses postgresql+asyncpg:// prefix (SQLAlchemy with asyncpg)
    - None: Standard postgresql:// format (default)

    Args:
        url: The PostgreSQL connection URL to convert.
        driver: Target driver format. If None, returns standard postgresql:// format.

    Returns:
        The URL formatted for the specified driver.

    Examples:
        >>> convert_pg_url("postgresql://user:pass@host/db", "psycopg")
        'postgresql+psycopg://user:pass@host/db'
        >>> convert_pg_url("postgresql+psycopg://user:pass@host/db", None)
        'postgresql://user:pass@host/db'
        >>> convert_pg_url("postgres://user:pass@host/db", "psycopg2")
        'postgresql+psycopg2://user:pass@host/db'
        >>> convert_pg_url("postgresql://user:pass@host/db", "asyncpg")
        'postgresql+asyncpg://user:pass@host/db'
    """
    if not url or "://" not in url:
        return url

    # Split protocol and rest of URL
    protocol, rest = url.split("://", 1)

    # Convert to target format
    if driver == "psycopg":
        return f"postgresql+psycopg://{rest}"
    elif driver == "psycopg2":
        return f"postgresql+psycopg2://{rest}"
    elif driver == "asyncpg":
        return f"postgresql+asyncpg://{rest}"
    else:
        # None uses standard format
        return f"postgresql://{rest}"


async def verify_connection(url: str) -> bool:
    """Attempt to connect to Postgres using ``psycopg`` async.

    Args:
        url: Connection URL.

    Returns:
        ``True`` if the connection succeeds, ``False`` otherwise.
    """
    error = await _connection_failure(url)
    if error is not None:
        logger.error("Could not connect to Postgres (%s)", type(error).__name__)
        return False
    return True


async def connection_error(url: str) -> Optional[str]:
    """Connect to Postgres once, and say why that failed.

    Args:
        url: Connection URL.

    Returns:
        ``None`` if the connection succeeds; otherwise the driver's reason in
        one line, such as ``connection to server at "127.0.0.1", port 5432
        failed: Connection refused``. It names the server, never the password.
    """
    error = await _connection_failure(url)
    return _first_line(error) if error is not None else None


async def _connection_failure(url: str) -> Exception | None:
    """Check once so startup can explain a failure while logs only name its type."""
    try:
        async with await psycopg.AsyncConnection.connect(url):
            logger.info("Successfully connected to Postgres at %s", connection_location(url) or "POSTGRES_URL")
        return None
    except Exception as exc:
        return exc


def connection_location(url: str) -> str:
    """``host:port/database`` of a connection URL, without its credentials; empty when it has none."""
    try:
        from urllib.parse import urlparse

        parsed = urlparse(url)
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        dbname = parsed.path.lstrip("/") if parsed.path else ""
        dbpart = f"/{dbname}" if dbname else ""
        return f"{host}{port}{dbpart}" if (host or dbpart) else ""
    except Exception:
        return ""


def _first_line(exc: Exception) -> str:
    """The first line of a connection error, without psycopg's generic prefix.

    psycopg follows that line with one line per address it tried, each
    repeating the same failure.
    """
    lines = str(exc).strip().splitlines()
    first = lines[0].strip() if lines else ""
    first = first.removeprefix("connection failed: ")
    if "://" in first or "password=" in first.lower():
        return type(exc).__name__
    return first or type(exc).__name__


async def validate_permissions(url: str, schema: Optional[str] = None) -> dict:
    """Test database permissions for the current user.

    This opt-in diagnostic creates test objects and rolls them back.
    Server startup and ``aion db migrate`` do not call it. The returned
    driver errors can contain connection details and should stay private.

    Args:
        url: Connection URL.
        schema: The schema the migrations create and write to; None for the
            deployment's SDK schema.

    Returns:
        Dictionary with test results. ``schema_exists`` says whether the
        schema was found; ``can_create_table`` whether the user can create a
        table in it - creating the schema first when it is missing, which
        takes the right to create schemas in the database;
        ``can_create_schema`` whether the user may create schemas at all.
    """
    schema = schema if schema is not None else sdk_schema()
    results = {
        "can_connect": False,
        "can_create_table": False,
        "can_create_schema": False,
        "schema_exists": False,
        "user_info": None,
        "current_database": None,
        "error": None
    }

    try:
        # Test connection
        async with await psycopg.AsyncConnection.connect(url) as conn:
            results["can_connect"] = True

            # Get user info
            async with conn.cursor() as cur:
                await cur.execute("SELECT current_user, current_database(), session_user")
                user_info = await cur.fetchone()
                if user_info:
                    results["user_info"] = {
                        "current_user": user_info[0],
                        "current_database": user_info[1],
                        "session_user": user_info[2]
                    }
                    results["current_database"] = user_info[1]

            # Test table creation in the schema migrations actually use, not
            # an unqualified name. Relying on the connection's default
            # search_path reports a false negative on a database that has no
            # "public" schema (dropped, or never created) even though the
            # migration itself creates the schema before writing to it.
            try:
                # Generate unique names to avoid conflicts with parallel executions
                unique_id = uuid.uuid4().hex[:8]
                test_table = f"_test_permissions_{unique_id}"
                lock_sql, lock_params = MIGRATION_LOCK.of(schema).psycopg("pg_advisory_xact_lock")

                async with conn.cursor() as cur:
                    # Test schema and table creation in a transaction that we'll rollback
                    await cur.execute("BEGIN")
                    # A migration runner creates a missing schema and commits
                    # it under the migration lock. Creating it beside one
                    # would race it on pg_namespace's unique index, so the
                    # check waits its turn and then finds the schema in place.
                    # The lock is the transaction's and goes with the rollback.
                    await cur.execute(lock_sql, lock_params)
                    results["schema_exists"] = await schema_exists(conn, schema)
                    if not results["schema_exists"]:
                        await cur.execute(f"CREATE SCHEMA {quote_identifier(schema)}")
                    await cur.execute(
                        f"CREATE TABLE {qualified(schema, test_table)} (id serial PRIMARY KEY)"
                    )
                    await cur.execute("ROLLBACK")
                    results["can_create_table"] = True
            except Exception as table_exc:
                await conn.rollback()
                results["can_create_table"] = False
                results["table_error"] = str(table_exc)

            # Test schema creation
            try:
                # Generate unique name to avoid conflicts with parallel executions
                unique_id = uuid.uuid4().hex[:8]
                test_schema = f"_test_schema_{unique_id}"

                async with conn.cursor() as cur:
                    # Test schema creation in a transaction that we'll rollback
                    await cur.execute("BEGIN")
                    await cur.execute(f"CREATE SCHEMA {quote_identifier(test_schema)}")
                    await cur.execute("ROLLBACK")
                    results["can_create_schema"] = True
            except Exception as schema_exc:
                results["can_create_schema"] = False
                results["schema_error"] = str(schema_exc)

    except Exception as exc:
        results["error"] = str(exc)

    return results
