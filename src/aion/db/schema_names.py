"""The names of the PostgreSQL schemas the SDK keeps its tables in.

The SDK keeps three schemas on a database: its own tables (``aion``), the
LangGraph checkpoints and store (``aion_langgraph``) and the ADK tables
(``aion_adk``). ``POSTGRES_SCHEMA_PREFIX`` puts a deployment's three in front
of a prefix of its own - ``support`` gives ``support_aion``, ``support_aion_langgraph`` and
``support_aion_adk`` - so that deployments sharing one database each keep their
own tables, which PostgreSQL grants to each deployment's database user apart.

A name is used exactly as built, case included: ``MyTestDB`` gives the schema
``MyTestDB_aion``. Every name the SDK writes into SQL is therefore a quoted
identifier (:func:`quote_identifier`, :func:`qualified`,
:func:`search_path_option`); written without quotes, PostgreSQL would fold it
to lower case and find another schema.

This module needs no database driver: the settings validate the prefix with
it before anything connects.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

__all__ = [
    "ADK_SCHEMA",
    "AION_SCHEMA",
    "LANGGRAPH_SCHEMA",
    "MAX_SCHEMA_PREFIX_LENGTH",
    "SchemaNames",
    "adk_schema",
    "langgraph_schema",
    "prefix_error",
    "prefixed",
    "qualified",
    "quote_identifier",
    "schema_names",
    "sdk_schema",
    "search_path_option",
]

AION_SCHEMA = "aion"
"""The schema of the SDK's own tables, without a prefix."""

LANGGRAPH_SCHEMA = "aion_langgraph"
"""The schema of the LangGraph checkpoint and store tables, without a prefix."""

ADK_SCHEMA = "aion_adk"
"""The schema of the ADK session, memory and artifact version tables, without a prefix."""

_IDENTIFIER_BYTES = 63
"""PostgreSQL's longest identifier (``NAMEDATALEN - 1``); a longer one is cut short without an error."""

MAX_SCHEMA_PREFIX_LENGTH = _IDENTIFIER_BYTES - len("_" + max((AION_SCHEMA, LANGGRAPH_SCHEMA, ADK_SCHEMA), key=len))
"""The longest prefix whose every schema name PostgreSQL keeps whole: 48 characters."""

_PREFIX_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")


def prefix_error(prefix: str) -> Optional[str]:
    """Why ``prefix`` cannot name the schemas, or None when it can.

    A prefix is ASCII letters, digits, ``_`` and ``-``, starts with a letter
    and is at most :data:`MAX_SCHEMA_PREFIX_LENGTH` characters. No space and
    no quote: the libpq connection option that sets the search path would
    need escaping of its own for them. No ``pg_`` in front: PostgreSQL keeps
    such schema names for its own.
    """
    if (
        not _PREFIX_PATTERN.fullmatch(prefix)
        or len(prefix) > MAX_SCHEMA_PREFIX_LENGTH
        or f"{prefix}_{AION_SCHEMA}".startswith("pg_")
    ):
        return (
            "POSTGRES_SCHEMA_PREFIX must be letters, digits, _ and -, start with a letter, "
            f"be at most {MAX_SCHEMA_PREFIX_LENGTH} characters and not start with pg_"
        )
    return None


def _configured_prefix() -> Optional[str]:
    # Read on every call, not at import: tests and the CLI set the settings
    # after this module is imported.
    from aion.db.settings import db_settings

    return db_settings.schema_prefix


def prefixed(schema: str, prefix: Optional[str] = None) -> str:
    """``schema`` as the deployment names it: behind ``prefix``, or the configured one.

    Args:
        schema: One of :data:`AION_SCHEMA`, :data:`LANGGRAPH_SCHEMA`,
            :data:`ADK_SCHEMA`.
        prefix: The prefix to apply; None applies ``POSTGRES_SCHEMA_PREFIX``.
    """
    prefix = prefix if prefix is not None else _configured_prefix()
    return f"{prefix}_{schema}" if prefix else schema


@dataclass(frozen=True)
class SchemaNames:
    """The three schemas of one deployment.

    Attributes:
        prefix: The prefix they are built with; None without one.
        sdk: The SDK's own tables, ``a2a-sdk``'s among them.
        langgraph: The LangGraph checkpoint and store tables.
        adk: The ADK session, memory and artifact version tables.
    """

    prefix: Optional[str]
    sdk: str
    langgraph: str
    adk: str

    def all(self) -> tuple[str, str, str]:
        """The three names, the SDK's first."""
        return self.sdk, self.langgraph, self.adk


def schema_names(prefix: Optional[str] = None) -> SchemaNames:
    """The schemas of the deployment with ``prefix``, or of the configured prefix when None."""
    prefix = prefix if prefix is not None else _configured_prefix()
    return SchemaNames(
        prefix=prefix or None,
        sdk=prefixed(AION_SCHEMA, prefix or ""),
        langgraph=prefixed(LANGGRAPH_SCHEMA, prefix or ""),
        adk=prefixed(ADK_SCHEMA, prefix or ""),
    )


def sdk_schema() -> str:
    """The configured deployment's schema of the SDK's own tables."""
    return prefixed(AION_SCHEMA)


def langgraph_schema() -> str:
    """The configured deployment's schema of the LangGraph tables."""
    return prefixed(LANGGRAPH_SCHEMA)


def adk_schema() -> str:
    """The configured deployment's schema of the ADK tables."""
    return prefixed(ADK_SCHEMA)


def quote_identifier(name: str) -> str:
    """``name`` as a quoted SQL identifier: ``MyTestDB_aion`` -> ``"MyTestDB_aion"``."""
    return '"' + name.replace('"', '""') + '"'


def qualified(schema: str, table: str) -> str:
    """A table of ``schema`` as SQL names it, for a statement or ``to_regclass``: ``"support_aion"."tasks"``."""
    return f"{quote_identifier(schema)}.{quote_identifier(table)}"


def search_path_option(schema: str) -> str:
    """The libpq ``options`` value that starts a connection with ``schema`` as its search path.

    Supavisor's session pooler requires a separate ``-c`` argument. Quote the
    schema to preserve its case and escape spaces and backslashes so the
    setting passes through as one argument.
    """
    value = quote_identifier(schema).replace("\\", "\\\\").replace(" ", "\\ ")
    return f"-c search_path={value}"
