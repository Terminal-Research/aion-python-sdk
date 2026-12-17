"""The database push notification config store: encryption keys and the dispatch cache.

The store hands a2a-sdk a ``MultiFernet`` in place of the single key a2a-sdk
expects. These tests go through a2a-sdk's own row conversion, so an a2a-sdk
release that starts using the key some other way fails here rather than on a
rotated deployment.

The configs read for delivery are kept for a second per task, but for a
task's outcome; a2a-sdk's reads and writes are stood in for, so the tests
count the reads.
"""

import asyncio
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from a2a.types import Artifact, Task, TaskArtifactUpdateEvent, TaskState, TaskStatus
from a2a.types.a2a_pb2 import TaskPushNotificationConfig
from cryptography.fernet import Fernet

from aion.server.tasks.push_config_store import AionDatabasePushNotificationConfigStore

OLD = Fernet.generate_key().decode()
NEW = Fernet.generate_key().decode()


def store(*keys: str) -> AionDatabasePushNotificationConfigStore:
    return AionDatabasePushNotificationConfigStore(engine=Mock(), encryption_keys=keys)


def written_by(writer: AionDatabasePushNotificationConfigStore):
    config = TaskPushNotificationConfig(id="config-1", url="https://example.com/hook")
    return writer._to_orm("task-1", config, "owner-1")


def test_a_rotated_store_reads_configs_written_under_the_old_key():
    row = written_by(store(OLD))

    assert store(NEW, OLD)._from_orm(row).url == "https://example.com/hook"


def test_the_first_key_encrypts():
    row = written_by(store(NEW, OLD))

    assert Fernet(NEW.encode()).decrypt(row.config_data)


def test_a_config_under_a_key_no_longer_listed_is_unreadable():
    """a2a-sdk skips such a row when it reads a task's configs; see open-items.md."""
    row = written_by(store(OLD))

    with pytest.raises(ValueError):
        store(NEW)._from_orm(row)


def test_no_keys_store_plaintext():
    row = written_by(store())

    assert b"https://example.com/hook" in row.config_data


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class _Database:
    """Stands in for a2a-sdk's reads and writes, counting the reads."""

    def __init__(self) -> None:
        self.configs: dict[str, list[TaskPushNotificationConfig]] = {}
        self.reads = 0
        self.read_started = None
        self.read_may_finish = None

    async def get_info_for_dispatch(self, store, task_id):
        self.reads += 1
        configs = list(self.configs.get(task_id, []))
        if self.read_started is not None:
            self.read_started.set()
            await self.read_may_finish.wait()
        return configs

    async def set_info(self, store, task_id, config, context):
        self.configs.setdefault(task_id, []).append(config)
        return config

    async def delete_info(self, store, task_id, context, config_id=None):
        self.configs.pop(task_id, None)


@pytest.fixture
def database(monkeypatch):
    from a2a.server.tasks.database_push_notification_config_store import DatabasePushNotificationConfigStore

    fake = _Database()
    for name in ("get_info_for_dispatch", "set_info", "delete_info"):
        method = getattr(fake, name)

        async def standing_in(store, *args, _method=method, **kwargs):
            return await _method(store, *args, **kwargs)

        monkeypatch.setattr(DatabasePushNotificationConfigStore, name, standing_in)
    return fake


@pytest.fixture
def clock():
    return _Clock()


def cached_store(clock) -> AionDatabasePushNotificationConfigStore:
    return AionDatabasePushNotificationConfigStore(engine=Mock(), clock=clock)


def hook(config_id: str) -> TaskPushNotificationConfig:
    return TaskPushNotificationConfig(id=config_id, url=f"https://example.com/{config_id}")


class TestDispatchConfigCache:
    """Delivery reads a task's configs for every event; the store reads them once a second."""

    async def test_a_burst_of_events_reads_the_configs_once(self, database, clock):
        database.configs["task-1"] = [hook("a")]
        store = cached_store(clock)

        for _ in range(5):
            assert [config.id for config in await store.get_info_for_dispatch("task-1")] == ["a"]
            clock.now += 0.1

        assert database.reads == 1

    async def test_a_task_without_configs_is_cached_too(self, database, clock):
        store = cached_store(clock)

        assert await store.get_info_for_dispatch("task-1") == []
        assert await store.get_info_for_dispatch("task-1") == []

        assert database.reads == 1

    async def test_the_configs_are_read_again_once_the_ttl_has_passed(self, database, clock):
        """What another server set reaches this one's deliveries within a second."""
        store = cached_store(clock)
        assert await store.get_info_for_dispatch("task-1") == []
        database.configs["task-1"] = [hook("set-elsewhere")]

        clock.now += 0.99
        assert await store.get_info_for_dispatch("task-1") == []
        clock.now += 0.01
        assert [config.id for config in await store.get_info_for_dispatch("task-1")] == ["set-elsewhere"]
        assert database.reads == 2

    async def test_a_config_set_here_drops_the_tasks_entry_at_once(self, database, clock):
        store = cached_store(clock)
        assert await store.get_info_for_dispatch("task-1") == []

        await store.set_info("task-1", hook("a"), Mock())

        assert [config.id for config in await store.get_info_for_dispatch("task-1")] == ["a"]

    async def test_a_config_deleted_here_drops_the_tasks_entry_at_once(self, database, clock):
        database.configs["task-1"] = [hook("a")]
        store = cached_store(clock)
        assert len(await store.get_info_for_dispatch("task-1")) == 1

        await store.delete_info("task-1", Mock(), "a")

        assert await store.get_info_for_dispatch("task-1") == []

    async def test_other_tasks_keep_their_entries(self, database, clock):
        store = cached_store(clock)
        await store.get_info_for_dispatch("task-1")
        await store.get_info_for_dispatch("task-2")

        await store.set_info("task-1", hook("a"), Mock())
        await store.get_info_for_dispatch("task-2")

        assert database.reads == 2

    async def test_a_read_a_write_overlapped_is_not_kept(self, database, clock):
        """The read may have selected the configs from before the write."""
        store = cached_store(clock)
        database.read_started = asyncio.Event()
        database.read_may_finish = asyncio.Event()
        reading = asyncio.create_task(store.get_info_for_dispatch("task-1"))
        await database.read_started.wait()

        await store.set_info("task-1", hook("a"), Mock())
        database.read_may_finish.set()
        assert await reading == []
        database.read_started = None

        assert [config.id for config in await store.get_info_for_dispatch("task-1")] == ["a"]

    async def test_a_caller_changing_the_list_does_not_change_the_cache(self, database, clock):
        database.configs["task-1"] = [hook("a")]
        store = cached_store(clock)

        (await store.get_info_for_dispatch("task-1")).clear()

        assert len(await store.get_info_for_dispatch("task-1")) == 1

    async def test_expired_entries_are_dropped(self, database, clock):
        store = cached_store(clock)
        for index in range(3):
            await store.get_info_for_dispatch(f"task-{index}")
        clock.now += 1.0

        await store.get_info_for_dispatch("task-new")

        assert list(store._dispatch_configs) == ["task-new"]


class TestOutcomeDispatch:
    """A task's outcome is pushed to the webhooks the task has when it is sent."""

    async def test_an_outcome_reaches_a_webhook_another_server_set_within_the_ttl(self, database, clock):
        from aion.server.tasks.push_sender import AionPushNotificationSender, send_with_link_scope

        store = cached_store(clock)
        client = Mock()
        client.post = AsyncMock(
            side_effect=lambda url, **_: httpx.Response(200, request=httpx.Request("POST", url))
        )
        sender = AionPushNotificationSender(httpx_client=client, config_store=store)
        chunk = TaskArtifactUpdateEvent(
            task_id="task-1", context_id="ctx", artifact=Artifact(artifact_id="aion:stream-delta")
        )
        outcome = Task(id="task-1", context_id="ctx", status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED))
        await send_with_link_scope(sender, "task-1", chunk, None)
        database.configs["task-1"] = [hook("set-elsewhere")]
        clock.now += 0.5

        await send_with_link_scope(sender, "task-1", chunk, None)
        await sender.drain()
        assert client.post.await_count == 0, "a chunk within the TTL read the configs again"

        await send_with_link_scope(sender, "task-1", outcome, None)
        await sender.drain()

        assert [call.args[0] for call in client.post.await_args_list] == ["https://example.com/set-elsewhere"]
        assert database.reads == 2
