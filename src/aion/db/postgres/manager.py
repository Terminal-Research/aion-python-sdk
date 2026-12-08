from typing import Optional, override

from aion.core.db import DbManagerProtocol
import logging
from aion.core.metaclasses import SingletonABCMeta
from opentelemetry import context as otel_context
from psycopg_pool import AsyncConnectionPool
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from aion.db.postgres.utils import convert_pg_url
from aion.db.schema_names import sdk_schema, search_path_option
from aion.db.settings import db_settings

# Not deployment-specific enough to warrant their own environment variables;
# fixed here rather than duplicated as knobs alongside pool_min_size/pool_max_size.
_PSYCOPG_POOL_TIMEOUT_SECONDS = 30.0
_PSYCOPG_POOL_MAX_WAITING = 20
_SQLALCHEMY_POOL_PRE_PING = True


class DbManager(DbManagerProtocol, metaclass=SingletonABCMeta):
    """PostgreSQL database manager implementation.

    Implements DbManagerProtocol to provide database connectivity
    using psycopg for connection pooling and SQLAlchemy for ORM operations.
    """

    def __init__(self):
        """Initialize the database manager with no active pool."""
        self._pool: Optional[AsyncConnectionPool] = None
        self._engine = None
        self._session_factory = None
        self._dsn: Optional[str] = None
        self._logger: Optional[logging.Logger] = None

    @property
    def logger(self) -> logging.Logger:
        if not self._logger:
            self._logger = logging.getLogger(__name__)
        return self._logger

    @property
    @override
    def is_initialized(self) -> bool:
        """Check if the database pool is initialized and open."""
        return self._pool is not None and not self._pool.closed

    @override
    async def initialize(self, dsn: str) -> None:
        """Initialize the database connection pool.

        Args:
            dsn: PostgreSQL connection string.
        """
        if self.is_initialized:
            self.logger.warning("Database already initialized")
            return

        self._dsn = dsn

        # Initialize psycopg pool
        self._pool = AsyncConnectionPool(
            dsn,
            min_size=db_settings.pool_min_size,
            max_size=db_settings.pool_max_size,
            max_idle=300,
            max_lifetime=3600,
            timeout=_PSYCOPG_POOL_TIMEOUT_SECONDS,
            max_waiting=_PSYCOPG_POOL_MAX_WAITING,
            open=False,
            kwargs={"options": search_path_option(sdk_schema())},
        )

        # Pool workers copy the current context and live beyond initialization.
        # Detach tracing only while creating them; readiness and its failures
        # still belong to the caller's initialization span.
        token = otel_context.attach(otel_context.Context())
        try:
            await self._pool.open()
        finally:
            otel_context.detach(token)
        await self._pool.wait()

        # Initialize SQLAlchemy engine and session factory
        self._setup_sqlalchemy()

        self.logger.info(f"Pool created with {self._pool.get_stats()}")

    def _setup_sqlalchemy(self) -> None:
        """Setup SQLAlchemy engine and session factory."""
        if not self._dsn:
            raise RuntimeError("DSN not available for SQLAlchemy setup")

        sqlalchemy_dsn = convert_pg_url(self._dsn, driver="psycopg")

        self._engine = create_async_engine(
            sqlalchemy_dsn,
            connect_args={"options": search_path_option(sdk_schema())},
            pool_size=db_settings.pool_min_size,
            max_overflow=db_settings.pool_max_size - db_settings.pool_min_size,
            pool_pre_ping=_SQLALCHEMY_POOL_PRE_PING,
            echo=False,  # Set to True for SQL debugging
        )

        self._session_factory = async_sessionmaker(
            self._engine,
            class_=AsyncSession,
            expire_on_commit=False
        )

    @override
    def get_pool(self) -> AsyncConnectionPool:
        """Get the active connection pool.

        Returns:
            Active PostgreSQL connection pool.

        Raises:
            RuntimeError: If pool is not initialized.
        """
        if not self._pool:
            self.logger.error("No database connection pool initialized.")
            raise RuntimeError("Pool not initialized")
        return self._pool

    @override
    def get_engine(self):
        """Get the SQLAlchemy async engine."""
        if not self._engine:
            self.logger.error("SQLAlchemy engine not initialized.")
            raise RuntimeError("Engine not initialized")
        return self._engine

    @override
    def get_dsn(self) -> str:
        """Get the database connection string (DSN).

        Returns:
            Database connection string used during initialization.

        Raises:
            RuntimeError: If manager is not initialized.
        """
        if not self._dsn:
            self.logger.error("Database DSN not available.")
            raise RuntimeError("DSN not initialized")
        return self._dsn

    def get_session_factory(self):
        """Get SQLAlchemy session factory."""
        if not self._session_factory:
            self.logger.error("SQLAlchemy session factory not initialized.")
            raise RuntimeError("Session factory not initialized")
        return self._session_factory

    def get_session(self) -> AsyncSession:
        """Get new SQLAlchemy session."""
        session_factory = self.get_session_factory()
        return session_factory()

    async def close(self) -> None:
        """Close the database connection pool and cleanup resources."""
        if self._engine:
            await self._engine.dispose()
            self._engine = None
            self._session_factory = None

        if self._pool:
            self.logger.info('Closing database connection pool')
            await self._pool.close()
            self._pool = None
            self.logger.info('Database connection pool closed')


db_manager = DbManager()
