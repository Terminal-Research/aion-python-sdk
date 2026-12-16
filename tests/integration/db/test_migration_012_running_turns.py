"""Migration 012 indexes the task journal by task and position, and records the turn that answers in each context.

A subscriber of a task reads its events after the position it has seen; the
index on ``(task_id, seq)`` answers that read from the new rows alone.
``context_reservations`` gains ``turn_task_id`` and ``turn_taken_at``, both
nullable: a context reserved before the upgrade keeps its row as it was, with
no turn holding it. The downgrade drops only what the upgrade added.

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

EVENTS = "task_events"
RESERVATIONS = "context_reservations"
TURN_COLUMNS = {"turn_task_id", "turn_taken_at"}


@pytest.fixture
def at_revision_011():
    """The schema at 011, with one context reserved; restored to head afterwards."""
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
    command.downgrade(alembic_config, "011")
    with engine.begin() as connection:
        connection.execute(text(f"TRUNCATE {RESERVATIONS} CASCADE"))
        connection.execute(
            text(
                f"INSERT INTO {RESERVATIONS} (agent_id, context_id, kind, owner_scope) "
                "VALUES ('agent', 'ctx', 'private', 'alice')"
            )
        )
    try:
        yield engine
    finally:
        with engine.begin() as connection:
            connection.execute(text(f"TRUNCATE {RESERVATIONS} CASCADE"))
        command.upgrade(alembic_config, "head")
        engine.dispose()


def _indexes(engine) -> dict[str, list[str]]:
    with engine.connect() as connection:
        return {
            index["name"]: index["column_names"]
            for index in inspect(connection).get_indexes(EVENTS, schema=AION_SCHEMA)
        }


def _columns(engine) -> dict[str, bool]:
    with engine.connect() as connection:
        return {
            column["name"]: column["nullable"]
            for column in inspect(connection).get_columns(RESERVATIONS, schema=AION_SCHEMA)
        }


def test_the_upgrade_indexes_the_journal_by_task_and_position(at_revision_011):
    engine = at_revision_011
    assert _indexes(engine) == {"ix_task_events_task_id": ["task_id"]}

    command.upgrade(alembic_config, "012")

    assert _indexes(engine) == {
        "ix_task_events_task_id": ["task_id"],
        "ix_task_events_task_id_seq": ["task_id", "seq"],
    }


def test_the_upgrade_adds_the_turn_columns_empty_for_existing_contexts(at_revision_011):
    engine = at_revision_011
    before = _columns(engine)
    assert TURN_COLUMNS.isdisjoint(before)

    command.upgrade(alembic_config, "012")

    after = _columns(engine)
    assert {name: after[name] for name in TURN_COLUMNS} == {"turn_task_id": True, "turn_taken_at": True}
    assert set(after) - TURN_COLUMNS == set(before)
    with engine.connect() as connection:
        row = connection.execute(
            text(f"SELECT kind, owner_scope, turn_task_id, turn_taken_at FROM {RESERVATIONS}")
        ).one()
    assert tuple(row) == ("private", "alice", None, None)


def test_the_downgrade_drops_only_what_the_upgrade_added(at_revision_011):
    engine = at_revision_011
    indexes, columns = _indexes(engine), _columns(engine)
    command.upgrade(alembic_config, "012")

    command.downgrade(alembic_config, "011")

    assert _indexes(engine) == indexes
    assert _columns(engine) == columns
    with engine.connect() as connection:
        assert connection.execute(text(f"SELECT count(*) FROM {RESERVATIONS}")).scalar() == 1
