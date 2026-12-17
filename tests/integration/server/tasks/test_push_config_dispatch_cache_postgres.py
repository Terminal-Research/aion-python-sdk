"""The push configs a server reads for delivery, kept for a second, over PostgreSQL.

Two stores over one migrated database stand for two servers of one agent. A
config written through one store drops that store's entry at once; the other
store delivers to it once its own entry has expired.
"""

from __future__ import annotations

import pytest
from a2a.server.context import ServerCallContext
from a2a.types.a2a_pb2 import TaskPushNotificationConfig
from sqlalchemy import text

from .postgres_support import POSTGRES_TEST_URL, prepared_database

from aion.db.postgres.constants import AION_SCHEMA  # noqa: E402 - after postgres_support
from aion.server.tasks.push_config_store import AionDatabasePushNotificationConfigStore  # noqa: E402

pytestmark = pytest.mark.skipif(not POSTGRES_TEST_URL, reason="POSTGRES_TEST_URL is not set")

CALLER = ServerCallContext()


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
async def db():
    async with prepared_database() as manager:
        async with manager.get_session() as session:
            await session.execute(text("TRUNCATE push_notification_configs"))
            await session.commit()
        yield manager


def _server(db, clock: _Clock) -> AionDatabasePushNotificationConfigStore:
    engine = db.get_engine().execution_options(schema_translate_map={None: AION_SCHEMA})
    return AionDatabasePushNotificationConfigStore(engine=engine, clock=clock)


def _config(config_id: str) -> TaskPushNotificationConfig:
    return TaskPushNotificationConfig(id=config_id, url=f"https://example.com/{config_id}")


async def test_a_config_written_on_another_server_is_delivered_to_once_the_entry_expires(db) -> None:
    clock = _Clock()
    here, there = _server(db, clock), _server(db, clock)
    assert await here.get_info_for_dispatch("task-1") == []

    await there.set_info("task-1", _config("hook"), CALLER)

    assert await here.get_info_for_dispatch("task-1") == [], "the empty result was not kept"
    assert [config.id for config in await there.get_info_for_dispatch("task-1")] == ["hook"]
    clock.now += 1.0
    assert [config.id for config in await here.get_info_for_dispatch("task-1")] == ["hook"]


async def test_a_config_deleted_on_another_server_stops_receiving_once_the_entry_expires(db) -> None:
    clock = _Clock()
    here, there = _server(db, clock), _server(db, clock)
    await here.set_info("task-1", _config("hook"), CALLER)
    assert len(await here.get_info_for_dispatch("task-1")) == 1

    await there.delete_info("task-1", CALLER, "hook")

    assert len(await here.get_info_for_dispatch("task-1")) == 1
    clock.now += 1.0
    assert await here.get_info_for_dispatch("task-1") == []
