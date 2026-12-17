"""The PostgreSQL push notification config store, with several encryption keys."""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import Any

from a2a.server.context import ServerCallContext
from a2a.server.tasks.database_push_notification_config_store import (
    DatabasePushNotificationConfigStore,
)
from a2a.types.a2a_pb2 import TaskPushNotificationConfig

__all__ = ["AionDatabasePushNotificationConfigStore", "DISPATCH_CONFIGS_TTL_SECONDS"]

DISPATCH_CONFIGS_TTL_SECONDS = 1.0
"""How long the configs a task's events are delivered to are read once for."""


class AionDatabasePushNotificationConfigStore(DatabasePushNotificationConfigStore):
    """a2a-sdk's database config store with several encryption keys and a short dispatch cache.

    a2a-sdk takes a single Fernet key. This store takes the deployment's list
    of keys and gives a2a-sdk a ``MultiFernet`` in its place: the first key
    encrypts every config written, and a config written under any key in the
    list is still read. a2a-sdk touches the key only through its
    ``encrypt``/``decrypt`` calls, which ``MultiFernet`` provides with the
    same signatures and the same ``InvalidToken`` on failure.

    A config encrypted under a key no longer in the list cannot be read.
    a2a-sdk logs it and leaves it out of what it returns, so delivery goes on
    to the task's other configs.

    The push sender reads a task's configs (``get_info_for_dispatch``) for
    every event it delivers, every chunk of a streamed answer included. The
    configs read for a task are kept for ``DISPATCH_CONFIGS_TTL_SECONDS``, a
    task without configs as well, so a burst of events costs one read. A
    config set or deleted through this store drops the task's entry at once;
    one set or deleted on another server reaches this one's deliveries once
    the entry expires, within the TTL. A task's outcome is read afresh: the
    sender drops the entry before it (``forget_dispatch_configs``), since an
    outcome pushed to a list that is a second old would miss a webhook
    created on another server meanwhile, and nothing is pushed after it. The
    read endpoints (``get_info``) are not cached.

    The table is the SDK migrations' (revision ``009``), so the store never
    creates it: a2a-sdk's ``create_table`` is off.
    """

    def __init__(
        self,
        *args: Any,
        encryption_keys: Sequence[str] = (),
        dispatch_ttl_seconds: float = DISPATCH_CONFIGS_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        **kwargs: Any,
    ) -> None:
        """Build the store, encrypting with the first key and decrypting with all of them.

        Args:
            *args: Passed to a2a-sdk's store.
            encryption_keys: Fernet keys, the encrypting key first. Empty
                stores configs unencrypted.
            dispatch_ttl_seconds: How long a task's configs read for delivery
                are kept.
            clock: The monotonic clock the TTL is measured on.
            **kwargs: Passed to a2a-sdk's store.
        """
        kwargs.setdefault("create_table", False)
        super().__init__(*args, **kwargs)
        if encryption_keys:
            from cryptography.fernet import Fernet, MultiFernet

            self._fernet = MultiFernet([Fernet(key.encode("utf-8")) for key in encryption_keys])
        self._dispatch_ttl_seconds = dispatch_ttl_seconds
        self._clock = clock
        # task id -> (expiry, configs). Every entry lives for the same TTL and
        # a refreshed one moves to the end, so the entries are in expiry
        # order and the expired ones are at the front.
        self._dispatch_configs: OrderedDict[str, tuple[float, list[TaskPushNotificationConfig]]] = OrderedDict()
        # Counts the config writes made through this store. A read that a
        # write overlapped may have selected the configs from before it, and
        # is not kept.
        self._config_writes = 0

    async def get_info_for_dispatch(self, task_id: str) -> list[TaskPushNotificationConfig]:
        """The task's configs across all owners, read at most once per TTL.

        Returns:
            A new list of the configs; an empty one when the task has none.
        """
        now = self._clock()
        self._drop_expired(now)
        entry = self._dispatch_configs.get(task_id)
        if entry is not None:
            return list(entry[1])
        writes = self._config_writes
        configs = await super().get_info_for_dispatch(task_id)
        if writes == self._config_writes and self._dispatch_ttl_seconds > 0:
            self._dispatch_configs[task_id] = (self._clock() + self._dispatch_ttl_seconds, list(configs))
            self._dispatch_configs.move_to_end(task_id)
        return list(configs)

    async def set_info(
        self,
        task_id: str,
        notification_config: TaskPushNotificationConfig,
        context: ServerCallContext,
    ) -> TaskPushNotificationConfig:
        """Set or update a config, and drop the task's cached configs."""
        try:
            return await super().set_info(task_id, notification_config, context)
        finally:
            self.forget_dispatch_configs(task_id)

    async def delete_info(
        self,
        task_id: str,
        context: ServerCallContext,
        config_id: str | None = None,
    ) -> None:
        """Delete configs, and drop the task's cached configs."""
        try:
            await super().delete_info(task_id, context, config_id)
        finally:
            self.forget_dispatch_configs(task_id)

    def forget_dispatch_configs(self, task_id: str) -> None:
        """Drop the task's cached configs: its next delivery reads them from the database.

        A read in flight meanwhile is not kept either.
        """
        self._config_writes += 1
        self._dispatch_configs.pop(task_id, None)

    def _drop_expired(self, now: float) -> None:
        while self._dispatch_configs:
            task_id, (expiry, _) = next(iter(self._dispatch_configs.items()))
            if expiry > now:
                return
            del self._dispatch_configs[task_id]
