"""Startup and the migration command decide separately for each installed schema."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from aion.adk.server.plugin import ADKPlugin
from aion.db.postgres.migrations import SchemaCheck, SchemaState, migrate
from aion.langgraph.server.plugin import LangGraphPlugin
from aion.server import database


@pytest.mark.parametrize(
    "sdk, langgraph, adk",
    [
        (SchemaState.CURRENT, SchemaState.CURRENT, SchemaState.CURRENT),
        (SchemaState.CURRENT, SchemaState.BEHIND, SchemaState.AHEAD),
        (SchemaState.BEHIND, SchemaState.CURRENT, SchemaState.BEHIND),
        (SchemaState.AHEAD, SchemaState.AHEAD, SchemaState.CURRENT),
    ],
)
async def test_startup_runs_only_required_migrations(monkeypatch, caplog, sdk, langgraph, adk):
    manager = Mock()
    monkeypatch.setattr(migrate, "check_sdk_schema", AsyncMock(return_value=SchemaCheck("SDK", sdk, "revision")))
    monkeypatch.setattr(migrate, "log_migrations", revisions := Mock())
    monkeypatch.setattr(migrate.command, "upgrade", upgrade := Mock())
    monkeypatch.setattr(migrate.config, "cmd_opts", SimpleNamespace())
    graph, google = LangGraphPlugin(), ADKPlugin()
    for plugin, state in ((graph, langgraph), (google, adk)):
        plugin.check_database = AsyncMock(return_value=SchemaCheck(plugin.name(), state, "revision"))
        plugin.migrate_database = AsyncMock()
    monkeypatch.setattr(database, "discover_installed_plugins", AsyncMock(return_value=[graph, google]))

    await database.prepare_database(manager)

    assert revisions.call_count == upgrade.call_count == int(sdk is SchemaState.BEHIND)
    graph.check_database.assert_awaited_once_with(manager)
    google.check_database.assert_awaited_once_with(manager)
    assert graph.migrate_database.await_count == int(langgraph is SchemaState.BEHIND)
    # The session check cannot verify ADK's indexes or schema metadata.
    assert google.migrate_database.await_count == int(adk is not SchemaState.AHEAD)
    assert caplog.text.count("newer than this SDK version") == (sdk, langgraph, adk).count(SchemaState.AHEAD)


async def test_a_plugin_without_a_check_still_runs_on_a_current_database(monkeypatch):
    plugin = LangGraphPlugin()
    plugin.check_database = AsyncMock(return_value=None)
    plugin.migrate_database = AsyncMock()
    monkeypatch.setattr(database, "discover_installed_plugins", AsyncMock(return_value=[plugin]))
    monkeypatch.setattr(database, "upgrade_to_head", AsyncMock())
    manager = Mock()

    await database.migrate_database(manager)

    plugin.migrate_database.assert_awaited_once_with(manager)
