"""Database constants for PostgreSQL schema and table names."""

# The schema names without a prefix, re-exported for the modules that import them from here.
from aion.db.schema_names import ADK_SCHEMA as ADK_SCHEMA
from aion.db.schema_names import AION_SCHEMA as AION_SCHEMA
from aion.db.schema_names import LANGGRAPH_SCHEMA as LANGGRAPH_SCHEMA

MIGRATION_ADVISORY_LOCK_KEY = 7_382_194_611
"""The advisory lock every runner of the SDK migrations, and the permission check before them, takes turns under.

The key of the schema without a prefix; a prefixed schema's lock is
``aion.db.postgres.schemas.MIGRATION_LOCK.of(schema)``.
"""

LANGGRAPH_SETUP_LOCK_KEY = 7_382_194_612
"""The advisory lock LangGraph's checkpoint and store migrations take turns under, without a prefix."""

ADK_SETUP_LOCK_KEY = 7_382_194_613
"""The advisory lock the ADK tables' migrations take turns under, without a prefix."""

ABANDONED_SWEEP_LOCK_CLASS = 1_914_276_053
"""The class (first key) of the advisory lock one server at a time takes to sweep an agent's abandoned tasks.

The second key is derived from the agent id, so each agent of a shared database has its own lock.
"""

TASKS_TABLE = "tasks"
TASK_MESSAGES_TABLE = "task_messages"
TASK_ARTIFACTS_TABLE = "task_artifacts"
TASK_VERSIONS_TABLE = "task_versions"
"""a2a-sdk's version table: one compare-and-swap counter per task (``a2a.server.models.TaskVersionModel``)."""
TASK_EVENTS_TABLE = "task_events"
"""a2a-sdk's append-only event journal (``a2a.server.models.TaskEventModel``)."""
CONTEXT_RESERVATIONS_TABLE = "context_reservations"
CONTEXT_BINDINGS_TABLE = "context_bindings"

ADK_LEGACY_USER_ID = "default-user"
"""The ``user_id`` every ADK session was saved under before sessions carried agent and owner."""
