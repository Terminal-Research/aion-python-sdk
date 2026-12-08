"""Pre-migration permission checks for the database migration user."""

from __future__ import annotations
import logging

from aion.db.postgres.errors import DatabasePermissionError, DatabaseUnavailableError
from aion.db.postgres.utils import validate_permissions, convert_pg_url
from aion.db.schema_names import quote_identifier, sdk_schema
from ..env import config

logger = logging.getLogger(__name__)


async def fail_if_no_permissions():
    """Test database permissions and fail if insufficient for migrations.

    This function checks if the current database user has permissions to create tables
    in the deployment's SDK schema, or to create that schema when it is missing.
    If not, it raises an error that says what is missing.

    Raises:
        DatabaseUnavailableError: The database does not accept a connection.
        DatabasePermissionError: The user may not create the schema or its tables.
    """
    # Get connection URL from Alembic config (convert from SQLAlchemy format to standard)
    conn_url = convert_pg_url(config.get_main_option("sqlalchemy.url"), driver=None)

    # Check permissions
    logger.debug("Testing database permissions before migrations")
    permissions = await validate_permissions(conn_url)

    if not permissions['can_connect']:
        raise DatabaseUnavailableError(
            f"Cannot connect to the database to migrate it: {permissions['error'] or 'unknown error'}"
        )

    schema = sdk_schema()
    user = permissions['user_info']['current_user'] if permissions['user_info'] else 'Unknown'
    database = permissions['current_database']
    if not permissions['can_create_table']:
        if permissions['schema_exists'] or permissions['can_create_schema']:
            error_msg = (
                f"User {user} may not create tables in schema {quote_identifier(schema)} "
                f"of database {database}, so migrations cannot run"
            )
        else:
            error_msg = (
                f"Schema {quote_identifier(schema)} does not exist in database {database} and user {user} "
                f"cannot create it; create it with CREATE SCHEMA {quote_identifier(schema)} "
                f"AUTHORIZATION {quote_identifier(user)}"
            )
        if 'table_error' in permissions:
            error_msg += f": {permissions['table_error']}"
        raise DatabasePermissionError(error_msg)

    # A user that owns the schemas made for it needs no right to create
    # schemas; it matters only while a schema is missing.
    if not permissions['schema_exists'] and not permissions['can_create_schema']:
        logger.warning("User cannot create schemas - this may limit some migration capabilities")
