"""LangGraph plugin for AION framework."""

import logging
from typing import Any, Optional, override

from aion.core.db import DbManagerProtocol
from aion.core.logging import AionLogger
from aion.db.postgres.migrations import SchemaCheck, combined_check
from aion.db.postgres.schemas import schema_operation
from aion.db.schema_names import langgraph_schema
from aion.server.plugins import AgentPluginProtocol

from .adapter import LangGraphAdapter


LANGGRAPH_TABLES_NAME = "LangGraph checkpoint and store tables"


class LangGraphPlugin(AgentPluginProtocol):
    """LangGraph framework plugin."""

    NAME = "langgraph"
    # The checkpoint and supported store checks read the same migration
    # numbers as setup. The server uses the store without a vector index.
    database_check_covers_setup = True

    def __init__(self):
        """Set up uninitialized plugin state; call initialize() before use."""
        self._db_manager: Optional[DbManagerProtocol] = None
        self._adapter: Optional[LangGraphAdapter] = None
        self._logger: Optional[AionLogger] = None

    @property
    def logger(self) -> AionLogger:
        """Lazily initialize and return the plugin logger."""
        if not self._logger:
            self._logger = logging.getLogger(__name__)
        return self._logger

    @override
    def name(self) -> str:
        """Return the plugin identifier used for registration."""
        return self.NAME

    @override
    async def initialize(self, db_manager: DbManagerProtocol, **deps: Any) -> None:
        """Wire up the db_manager and create the LangGraphAdapter instance."""
        self._db_manager = db_manager
        self._adapter = LangGraphAdapter(db_manager=db_manager)

    @override
    async def migrate_database(self, db_manager: DbManagerProtocol) -> None:
        """Run LangGraph's checkpoint and store migrations in the LangGraph schema.

        The store's only where the installed langgraph-checkpoint-postgres can
        keep the store on the server's pool (``store.postgres``).
        """
        from .checkpoint.backends.postgres import migrate_checkpoint_tables
        from .store.postgres import migrate_store_tables, postgres_store_supported

        with schema_operation(langgraph_schema(), "checkpoint migration"):
            await migrate_checkpoint_tables(db_manager)
        if postgres_store_supported():
            with schema_operation(langgraph_schema(), "store migration"):
                await migrate_store_tables(db_manager)

    @override
    async def check_database(self, db_manager: DbManagerProtocol) -> Optional[SchemaCheck]:
        """Report whether LangGraph's checkpoint and store migrations are applied, as one check."""
        from .checkpoint.backends.postgres import check_checkpoint_tables
        from .store.postgres import check_store_tables, postgres_store_supported

        with schema_operation(langgraph_schema(), "LangGraph revision check"):
            checks = [await check_checkpoint_tables(db_manager)]
            if postgres_store_supported():
                checks.append(await check_store_tables(db_manager))
        return combined_check(LANGGRAPH_TABLES_NAME, checks)

    @override
    async def teardown(self) -> None:
        """Cleanup plugin resources.

        Currently no cleanup is needed as the adapter doesn't hold
        resources that need explicit cleanup.
        """
        self._adapter = None
        self._db_manager = None

    @override
    def get_adapter(self) -> LangGraphAdapter:
        """Return the initialized LangGraphAdapter; raises RuntimeError if not yet initialized."""
        if not self._adapter:
            raise RuntimeError(
                f"{self.name()} plugin not initialized. Call initialize() first."
            )
        return self._adapter

    @override
    async def health_check(self) -> bool:
        """Return True if the adapter has been initialized."""
        return self._adapter is not None


__all__ = ["LangGraphPlugin"]
