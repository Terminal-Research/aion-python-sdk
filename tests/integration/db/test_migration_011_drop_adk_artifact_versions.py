"""Migration 011 drops the SDK schema's table of ADK artifact version numbers.

ADK keeps the numbers in its own schema, so 011 drops the table with whatever
rows it still holds, and its downgrade makes the table again as 010 left it.

Set ``POSTGRES_TEST_URL`` to enable these tests.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text

from aion.db.postgres.constants import AION_SCHEMA
from aion.db.postgres.migrations.env import config as alembic_config
from aion.db.postgres.utils import convert_pg_url
from aion.db.schema_names import search_path_option
from aion.db.settings import db_settings

pytestmark = [pytest.mark.timeout(120)]

TABLE = "adk_artifact_versions"


@pytest.fixture
def at_revision_010():
    """The schema at 010, with the table in the SDK's schema; restored to head afterwards."""
    test_url = os.getenv("POSTGRES_TEST_URL")
    if not test_url:
        pytest.skip("POSTGRES_TEST_URL is not set")
    db_settings.pg_url = test_url
    sync_url = convert_pg_url(test_url, driver="psycopg")
    alembic_config.set_main_option("sqlalchemy.url", sync_url)
    if not getattr(alembic_config, "cmd_opts", None):
        alembic_config.cmd_opts = SimpleNamespace()
    engine = create_engine(sync_url, connect_args={"options": search_path_option(AION_SCHEMA)})
    command.upgrade(alembic_config, "head")
    command.downgrade(alembic_config, "010")
    try:
        yield engine
    finally:
        command.upgrade(alembic_config, "head")
        engine.dispose()


def _tables(engine) -> set[str]:
    with engine.connect() as connection:
        return set(inspect(connection).get_table_names(schema=AION_SCHEMA))


def test_the_upgrade_drops_the_table_with_its_rows(at_revision_010):
    engine = at_revision_010
    with engine.begin() as connection:
        connection.execute(text(
            f"INSERT INTO {TABLE} (agent_id, owner_scope, context_id, artifact_name, version) "
            "VALUES ('agent', 'alice', 'ctx', 'report.txt', 3)"
        ))

    command.upgrade(alembic_config, "011")

    tables = _tables(engine)
    assert TABLE not in tables
    assert {"tasks", "task_artifacts", "context_reservations"} <= tables


def test_the_downgrade_makes_the_table_again_empty(at_revision_010):
    engine = at_revision_010
    command.upgrade(alembic_config, "011")

    command.downgrade(alembic_config, "010")

    with engine.connect() as connection:
        columns = [column["name"] for column in inspect(connection).get_columns(TABLE, schema=AION_SCHEMA)]
        rows = connection.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar_one()
    assert columns == ["agent_id", "owner_scope", "context_id", "artifact_name", "version", "created_at"]
    assert rows == 0
