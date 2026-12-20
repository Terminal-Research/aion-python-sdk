"""Database factory for managing database initialization and cleanup.

This module provides DbFactory which handles database connection setup and
resource cleanup. Migrations are ``aion.server.database``'s.
"""

import logging

from aion.db.settings import db_settings

from aion.db.postgres.errors import DatabaseUnavailableError
from aion.db.postgres.utils import connection_error, connection_location
from aion.db.postgres.manager import DbManager

logger = logging.getLogger(__name__)


class DbFactory:
    """Factory for database initialization and management.

    Handles:
    - Database connection verification
    - DbManager initialization
    - Resource cleanup
    """

    def __init__(self, db_manager: DbManager):
        """Initialize the database factory.

        Args:
            db_manager: Database manager instance to initialize
        """
        self.db_manager = db_manager

    async def initialize(self) -> bool:
        """Verify the database connection and initialize the manager on it.

        Returns:
            bool: True if PostgreSQL is ready, False only when ``POSTGRES_URL``
                is absent - the explicit single-process configuration.

        Raises:
            DatabaseUnavailableError: ``POSTGRES_URL`` is set but the database
                does not accept a connection. A configured PostgreSQL that
                turns out unreachable must stop startup rather than silently
                degrade to an in-memory store that one server instance alone
                can serve.
            RuntimeError: The manager fails to initialize on a database that
                accepted the connection.
        """
        pg_url = db_settings.pg_url
        if not pg_url:
            logger.debug("POSTGRES_URL environment variable not set, using in-memory data store")
            return False

        error = await connection_error(pg_url)
        if error is not None:
            await self.cleanup()
            location = connection_location(pg_url)
            target = f"the database POSTGRES_URL names ({location})" if location else "the database POSTGRES_URL names"
            raise DatabaseUnavailableError(
                f"Cannot connect to {target}: {error}. "
                "Start or fix the database, or unset POSTGRES_URL to run without one"
            )

        # Initialize database manager
        try:
            await self.db_manager.initialize(pg_url)
        except Exception as exc:
            logger.error("Failed to initialize database (%s)", type(exc).__name__)
            await self.cleanup()
            raise RuntimeError(
                "Configured PostgreSQL failed to initialize; refusing to "
                "fall back to an in-memory store"
            ) from None

        return True

    async def cleanup(self) -> None:
        """Close database connections if initialized."""
        if not self.db_manager.is_initialized:
            return

        try:
            await self.db_manager.close()
            logger.info("Database connections closed")
        except Exception as exc:
            logger.error("Error closing database", exc_info=exc)

    @property
    def is_initialized(self) -> bool:
        """Check if database is initialized.

        Returns:
            bool: True if db_manager is initialized
        """
        return self.db_manager.is_initialized


__all__ = ["DatabaseUnavailableError", "DbFactory"]
