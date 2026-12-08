"""Database configuration settings loaded from environment variables."""

import re
from typing import Optional
from urllib.parse import urlparse

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from aion.core.utils.env_settings import load_env_settings
from aion.db.schema_names import prefix_error

__all__ = ["DatabaseSettings", "db_settings"]


class DatabaseSettings(BaseSettings):
    """Pydantic settings for PostgreSQL database connectivity.

    Reads configuration from the process environment, which the ``aion`` CLI
    fills from a project's ``.env``. The primary variable is ``POSTGRES_URL``
    which must be a valid ``postgresql://`` connection string;
    ``POSTGRES_SCHEMA_PREFIX`` names the deployment's schemas
    (``aion.db.schema_names``). ``aion serve`` and ``aion db`` both read them,
    and neither needs ``aion.yaml`` for them.
    """

    model_config = SettingsConfigDict(
        case_sensitive=False,
        extra="ignore",
        hide_input_in_errors=True,
    )

    pg_url: Optional[str] = Field(
        default=None,
        alias="POSTGRES_URL",
        description="Postgres connection URL"
    )

    schema_prefix: Optional[str] = Field(
        default=None,
        alias="POSTGRES_SCHEMA_PREFIX",
        description=(
            "A prefix for the deployment's schemas, so that deployments sharing "
            "one database keep their tables apart: `support` gives `support_aion`, "
            "`support_aion_langgraph` and `support_aion_adk`. Unset, the schemas are "
            "`aion`, `aion_langgraph` and `aion_adk`. The name is kept as "
            "written, case included."
        ),
    )

    migrate_on_start: bool = Field(
        default=True,
        alias="DB_MIGRATE_ON_START",
        description=(
            "Whether a server applies the database migrations when it starts. "
            "With false it only checks them and refuses to start while the "
            "database is behind; apply them beforehand with `aion db migrate`, "
            "and the server's database user then needs no right to change the "
            "schema."
        ),
    )

    # Two separate pools sit in front of one PostgreSQL: SQLAlchemy serves
    # ``tasks`` and ADK, raw psycopg serves the LangGraph saver. Both are
    # sized from the same two knobs so the deployer reasons about one
    # connection budget (pods x processes x pools), checked against a given
    # PostgreSQL's ``max_connections``, instead of two pools' worth of
    # library-specific settings.
    pool_min_size: int = Field(
        default=2,
        alias="POSTGRES_POOL_MIN_SIZE",
        description="Minimum size of each PostgreSQL connection pool",
    )
    pool_max_size: int = Field(
        default=10,
        alias="POSTGRES_POOL_MAX_SIZE",
        description="Maximum size of each PostgreSQL connection pool",
    )

    @field_validator('pg_url')
    @classmethod
    def validate_postgres_url(cls, value: Optional[str]) -> Optional[str]:
        """Validate that the URL is a well-formed ``postgresql://`` connection string."""
        if value is None or value == "":
            return None

        if not re.match(r'^postgresql://.*', value):
            raise ValueError("Invalid PostgreSQL URL format; expected postgresql://")

        try:
            parsed = urlparse(value)
        except ValueError:
            raise ValueError("Failed to parse PostgreSQL URL") from None
        if not parsed.scheme or not parsed.netloc:
            raise ValueError("Invalid PostgreSQL URL structure; expected a host")

        return value

    @field_validator('schema_prefix')
    @classmethod
    def validate_schema_prefix(cls, value: Optional[str]) -> Optional[str]:
        """Refuse a prefix that cannot name the schemas whole; an empty one means none."""
        if value is None or value == "":
            return None
        error = prefix_error(value)
        if error:
            raise ValueError(error)
        return value

    def is_valid_pg_url(self) -> bool:
        """Return True if ``pg_url`` is set and has a parseable scheme and host."""
        if not self.pg_url:
            return False
        try:
            parsed = urlparse(self.pg_url)
            return bool(parsed.scheme and parsed.netloc)
        except Exception:
            return False

    @property
    def pg_db_name(self) -> Optional[str]:
        """Database name extracted from the connection URL, or None if URL is invalid."""
        if not self.is_valid_pg_url():
            return None
        try:
            parsed = urlparse(self.pg_url)
            return parsed.path.lstrip('/') if parsed.path else None
        except Exception:
            return None

    @property
    def pg_user_name(self) -> Optional[str]:
        """Username extracted from the connection URL, or None if URL is invalid."""
        if not self.is_valid_pg_url():
            return None
        try:
            return urlparse(self.pg_url).username
        except Exception:
            return None

    @property
    def pg_user_password(self) -> Optional[str]:
        """Password extracted from the connection URL, or None if URL is invalid."""
        if not self.is_valid_pg_url():
            return None
        try:
            return urlparse(self.pg_url).password
        except Exception:
            return None

    @property
    def pg_host(self) -> Optional[str]:
        """Hostname extracted from the connection URL, or None if URL is invalid."""
        if not self.is_valid_pg_url():
            return None
        try:
            return urlparse(self.pg_url).hostname
        except Exception:
            return None

    @property
    def pg_port(self) -> Optional[int]:
        """Port number extracted from the connection URL, or None if URL is invalid."""
        if not self.is_valid_pg_url():
            return None
        try:
            return urlparse(self.pg_url).port
        except Exception:
            return None


# The startup boundary reports validation failures through the configured
# logger. Neither the validators nor the error raised for them echo the DSN.
db_settings = load_env_settings(DatabaseSettings)
