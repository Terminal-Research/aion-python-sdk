"""Pre-migration permission checks for the database migration user."""

from __future__ import annotations
import logging

from aion.db.postgres.utils import validate_permissions, convert_pg_url
from aion.db.schema_names import quote_identifier, sdk_schema
from ..env import config

logger = logging.getLogger(__name__)


async def fail_if_no_permissions():
    """Test database permissions and fail if insufficient for migrations.

    This function checks if the current database user has permissions to create tables
    in the deployment's SDK schema, or to create that schema when it is missing.
    If not, it logs an error and raises an exception for the caller to handle.
    """
    # Get connection URL from Alembic config (convert from SQLAlchemy format to standard)
    conn_url = convert_pg_url(config.get_main_option("sqlalchemy.url"), driver=None)

    # Check permissions
    logger.debug("Testing database permissions before migrations")
    permissions = await validate_permissions(conn_url)

    if not permissions['can_connect']:
        logger.error("Cannot connect to database")
        if permissions['error']:
            logger.error(f"Connection error: {permissions['error']}")
        raise RuntimeError("Cannot connect to database; migrations cannot proceed")

    schema = sdk_schema()
    user = permissions['user_info']['current_user'] if permissions['user_info'] else 'Unknown'
    if not permissions['can_create_table']:
        if permissions['schema_exists'] or permissions['can_create_schema']:
            error_msg = f"Insufficient database permissions to create tables in schema {quote_identifier(schema)}"
        else:
            error_msg = (
                f"Schema {quote_identifier(schema)} does not exist and user {user} cannot create it; "
                f"create it with CREATE SCHEMA {quote_identifier(schema)} AUTHORIZATION {quote_identifier(user)}"
            )
        if 'table_error' in permissions:
            error_msg += f": {permissions['table_error']}"
        logger.error(error_msg)
        logger.error("Database migrations cannot proceed without table creation permissions")
        logger.error(f"Current user: {user}")
        logger.error(f"Current database: {permissions['current_database']}")
        raise PermissionError(error_msg)

    # A user that owns the schemas made for it needs no right to create
    # schemas; it matters only while a schema is missing.
    if not permissions['schema_exists'] and not permissions['can_create_schema']:
        logger.warning("User cannot create schemas - this may limit some migration capabilities")
