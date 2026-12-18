"""The channel of the task journal, what wakes a subscription of it, and how the listener decides.

The listener's connection and its checks need a PostgreSQL:
``tests/integration/server/tasks/test_task_event_notifications_postgres.py``.
Here the listener runs with its serving replaced, or its checks scripted.
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import Mock

import pytest

from aion.db.schema_names import MAX_SCHEMA_PREFIX_LENGTH
from aion.db.settings import db_settings
from aion.server.tasks import event_stream
from aion.server.tasks.event_stream import (
    CATCH_UP_IDS_PER_QUERY,
    MISSED_CHECKS_BEFORE_RECONNECT,
    TaskEventsListener,
    TaskWake,
    task_events_channel,
)

_Check = event_stream._Check
_State = event_stream._State

LISTEN_IDENTIFIER_BYTES = 63
"""The longest channel name ``LISTEN`` keeps; it cuts a longer one short without an error."""


@pytest.mark.parametrize(
    ("prefix", "channel"),
    [(None, "aion.events"), ("support", "support_aion.events"), ("MyTestDB", "MyTestDB_aion.events")],
)
def test_the_channel_is_the_sdk_schema_s_with_its_case(monkeypatch, prefix, channel) -> None:
    monkeypatch.setattr(db_settings, "schema_prefix", prefix)

    assert task_events_channel() == channel


def test_the_channel_of_the_longest_prefix_is_kept_whole_by_listen(monkeypatch) -> None:
    monkeypatch.setattr(db_settings, "schema_prefix", "p" * MAX_SCHEMA_PREFIX_LENGTH)

    assert len(task_events_channel().encode()) <= LISTEN_IDENTIFIER_BYTES


def _listener(notifying: bool) -> Mock:
    """What a wake asks its listener: whether notifications arrive."""
    return Mock(spec=TaskEventsListener, notifying=notifying)


async def test_a_write_announced_between_the_read_and_the_wait_is_not_lost() -> None:
    """The wake is armed before the read: a notification that lands before the wait ends it at once."""
    wake = TaskWake(_listener(notifying=True), "task-1")
    wake.arm()
    # ...the subscription reads the journal and finds nothing...
    wake.wake()

    await asyncio.wait_for(wake.wait(poll_interval_s=60), 1)


async def test_an_earlier_wake_is_forgotten_by_the_next_arming() -> None:
    wake = TaskWake(_listener(notifying=True), "task-1")
    wake.wake()
    wake.arm()

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(wake.wait(poll_interval_s=60), 0.1)


async def test_without_notifications_a_subscription_waits_one_poll_interval() -> None:
    wake = TaskWake(_listener(notifying=False), "task-1")
    wake.arm()

    await asyncio.wait_for(wake.wait(poll_interval_s=0.05), 1)


@pytest.mark.parametrize(
    ("server_version", "statements"),
    [
        (130012, ['LISTEN "aion.events"']),
        (140000, ["SET idle_session_timeout = 0", 'LISTEN "aion.events"']),
        (170002, ["SET idle_session_timeout = 0", 'LISTEN "aion.events"']),
    ],
    ids=["13", "14", "17"],
)
def test_the_listener_switches_idle_session_timeout_off_where_the_server_has_it(server_version, statements) -> None:
    assert event_stream._session_statements("aion.events", server_version) == statements


def _real_listener(**kwargs) -> TaskEventsListener:
    return TaskEventsListener(Mock(), lambda: "postgresql://unused", **kwargs)


async def _serving_forever(listener: TaskEventsListener) -> None:
    listener._change(_State.NOTIFYING)
    await asyncio.Event().wait()


async def _waiting(wake: TaskWake) -> asyncio.Task:
    """``wake`` armed and waited on as a subscription with nothing to read does."""
    wake.arm()
    waiting = asyncio.create_task(wake.wait(poll_interval_s=60))
    await asyncio.sleep(0)
    assert not waiting.done()
    return waiting


async def test_a_listener_stopped_from_outside_puts_its_subscriptions_on_polling_and_wakes_them(monkeypatch) -> None:
    """Its loop cancelling it, say: nothing would wake a subscription waiting for notifications."""
    listener = _real_listener()
    monkeypatch.setattr(listener, "_serve", lambda: _serving_forever(listener))
    wake = listener.watch("task-1")
    await asyncio.sleep(0)
    assert listener.notifying
    waiting = await _waiting(wake)

    listener._runner.cancel()

    await asyncio.wait_for(waiting, 1)
    assert not listener.notifying
    wake.close()
    await listener.aclose()


async def test_a_listener_that_fails_logs_it_and_puts_its_subscriptions_on_polling(monkeypatch, caplog) -> None:
    listener = _real_listener()
    failing = asyncio.Event()

    async def serve() -> None:
        listener._change(_State.NOTIFYING)
        await failing.wait()
        raise RuntimeError("broken")

    monkeypatch.setattr(listener, "_serve", serve)
    wake = listener.watch("task-1")
    await asyncio.sleep(0)
    waiting = await _waiting(wake)

    failing.set()

    await asyncio.wait_for(waiting, 1)
    assert not listener.notifying
    assert any(r.levelno == logging.ERROR and "listener stopped" in r.getMessage() for r in caplog.records)
    wake.close()
    await listener.aclose()


async def test_a_listener_started_again_wakes_its_subscriptions_to_read_once(monkeypatch) -> None:
    listener = _real_listener()
    monkeypatch.setattr(listener, "_serve", lambda: _serving_forever(listener))
    wake = listener.watch("task-1")
    await asyncio.sleep(0)
    listener._runner.cancel()
    await asyncio.sleep(0)
    waiting = await _waiting(wake)
    monkeypatch.setattr(listener, "_serve", lambda: asyncio.Event().wait())

    listener.start()

    await asyncio.wait_for(waiting, 1)
    wake.close()
    await listener.aclose()


async def test_closing_the_listener_out_of_time_reaches_its_caller(monkeypatch) -> None:
    """A shutdown that gives up on the listener is not held until the listener has stopped."""
    listener = _real_listener()
    stopped = asyncio.Event()

    async def stopping_slowly() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.5)
            stopped.set()

    monkeypatch.setattr(listener, "_serve", stopping_slowly)
    listener.start()
    await asyncio.sleep(0)
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(listener.aclose(), 0.05)

    assert loop.time() - started < 0.3
    assert not stopped.is_set()
    await asyncio.wait_for(stopped.wait(), 2)


def _scripted(listener: TaskEventsListener, results: list[_Check]) -> list[_Check]:
    """Make ``listener``'s checks find ``results`` in turn, then never end; returns what is left of them."""
    left = list(results)

    async def check() -> _Check:
        if not left:
            await asyncio.Event().wait()
        return left.pop(0)

    listener._check = check
    listener._lost = asyncio.Event()
    return left


async def test_one_missed_check_puts_the_subscriptions_on_polling_and_keeps_the_connection(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=event_stream.__name__)
    listener = _real_listener(check_interval_s=0.01)
    left = _scripted(listener, [_Check.ARRIVED, _Check.MISSED, _Check.ARRIVED, _Check.MISSED, _Check.SKIPPED])
    following = asyncio.create_task(listener._follow())
    states = []
    while left:
        await asyncio.sleep(0.005)
        states.append(listener._state)

    assert not following.done(), f"the connection was given up: {following.result()}"
    assert states[-1] is _State.POLLING
    assert [r.levelname for r in caplog.records if r.levelno >= logging.INFO] == ["WARNING", "INFO", "WARNING"]
    following.cancel()


@pytest.mark.parametrize(
    "results",
    [
        [_Check.MISSED] * MISSED_CHECKS_BEFORE_RECONNECT,
        [_Check.MISSED, _Check.SKIPPED, _Check.MISSED],
    ],
    ids=["in a row", "a skipped check between"],
)
async def test_missed_checks_in_a_row_give_the_connection_up(results) -> None:
    listener = _real_listener(check_interval_s=0.01)
    _scripted(listener, results)

    reason = await asyncio.wait_for(listener._follow(), 1)

    assert f"{MISSED_CHECKS_BEFORE_RECONNECT} check notifications in a row did not arrive" in reason


async def test_skipped_checks_keep_the_connection_and_the_mode() -> None:
    listener = _real_listener(check_interval_s=0.01)
    left = _scripted(listener, [_Check.ARRIVED] + [_Check.SKIPPED] * 5)
    following = asyncio.create_task(listener._follow())
    while left:
        await asyncio.sleep(0.005)
        assert listener.notifying

    assert not following.done()
    following.cancel()


async def test_a_lost_connection_is_given_up_at_once() -> None:
    listener = _real_listener(check_interval_s=60)
    _scripted(listener, [_Check.ARRIVED, _Check.ARRIVED])
    following = asyncio.create_task(listener._follow())
    await asyncio.sleep(0.01)

    listener._lost.set()

    assert await asyncio.wait_for(following, 1) == "the listener connection was lost"


class _Journal:
    """An engine whose catch-up reads answer from ``last_rows``, each task's last ``seq``; counts its queries."""

    def __init__(self, last_rows: dict[str, int], failing: bool = False) -> None:
        self.last_rows = last_rows
        self.failing = failing
        self.queries: list[list[str]] = []
        self.connections = 0

    def connect(self):
        journal = self

        class _Connection:
            async def __aenter__(self):
                journal.connections += 1
                return self

            async def __aexit__(self, *exc_info):
                return False

            async def execute(self, statement, parameters):
                journal.queries.append(list(parameters["ids"]))
                if journal.failing:
                    raise ConnectionError("the pool is exhausted")
                rows = [(task_id, journal.last_rows.get(task_id)) for task_id in parameters["ids"]]
                return Mock(all=Mock(return_value=rows))

        return _Connection()


def _catching_up(journal: _Journal) -> TaskEventsListener:
    return TaskEventsListener(journal, lambda: "postgresql://unused")


def _subscribed(listener: TaskEventsListener, task_id: str, cursor: int | None) -> TaskWake:
    wake = TaskWake(listener, task_id)
    wake.cursor = cursor
    listener._watching.setdefault(task_id, set()).add(wake)
    wake.arm()
    return wake


async def test_the_catch_up_wakes_only_the_subscriptions_behind_their_journal() -> None:
    journal = _Journal({"behind": 7, "level": 7, "empty-journal": None})
    listener = _catching_up(journal)
    behind = _subscribed(listener, "behind", cursor=6)
    reading_along = _subscribed(listener, "behind", cursor=7)
    level = _subscribed(listener, "level", cursor=7)
    empty = _subscribed(listener, "empty-journal", cursor=0)
    unplaced = _subscribed(listener, "level", cursor=None)

    await listener._catch_up()

    assert [wake._event.is_set() for wake in (behind, reading_along, level, empty, unplaced)] == [
        True, False, False, False, False
    ]


async def test_the_catch_up_asks_once_for_all_its_tasks_in_bounded_queries() -> None:
    journal = _Journal({})
    listener = _catching_up(journal)
    task_ids = [f"task-{n}" for n in range(CATCH_UP_IDS_PER_QUERY * 2 + 1)]
    for task_id in task_ids:
        _subscribed(listener, task_id, cursor=0)
        _subscribed(listener, task_id, cursor=0)

    await listener._catch_up()

    assert journal.connections == 1
    assert [len(ids) for ids in journal.queries] == [CATCH_UP_IDS_PER_QUERY, CATCH_UP_IDS_PER_QUERY, 1]
    assert sorted(sum(journal.queries, [])) == sorted(task_ids)


async def test_no_subscriptions_no_catch_up_query() -> None:
    journal = _Journal({})
    listener = _catching_up(journal)
    _subscribed(listener, "task-1", cursor=None)

    await listener._catch_up()

    assert journal.connections == 0 and journal.queries == []


async def test_a_failed_catch_up_is_logged_at_debug_and_changes_nothing(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=event_stream.__name__)
    journal = _Journal({}, failing=True)
    listener = _catching_up(journal)
    listener._change(_State.NOTIFYING)
    wake = _subscribed(listener, "task-1", cursor=0)

    await listener._catch_up()

    assert listener.notifying and not wake._event.is_set()
    records = [r for r in caplog.records if "catch subscriptions up" in r.getMessage()]
    assert records and all(r.levelno == logging.DEBUG for r in records)


async def test_the_listener_catches_up_at_every_check_interval_whatever_the_check_found() -> None:
    listener = _real_listener(check_interval_s=0.01)
    left = _scripted(listener, [_Check.ARRIVED, _Check.SKIPPED, _Check.MISSED, _Check.ARRIVED])
    caught_up: list[int] = []

    async def catch_up() -> None:
        caught_up.append(len(left))

    listener._catch_up = catch_up
    following = asyncio.create_task(listener._follow())
    while left:
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.02)
    following.cancel()

    assert caught_up[:4] == [3, 2, 1, 0]
