"""``PostgresTaskEventStream``: a task's journal followed by subscriptions PostgreSQL wakes.

The store announces every write that journals an event with one
``pg_notify`` in the write's transaction, and the stream's listener wakes the
task's subscriptions with it. These tests drive the real store, the real
stream and a real ``LISTEN`` connection:

* a write reaches a subscription at once, though its poll interval is far
  longer than the test;
* a listener connection the server kills puts the subscriptions back on
  polling, the listener reconnects, and the one read on recovery brings the
  event written meanwhile: nothing missed, nothing twice;
* a listener that receives nothing - connected to a database the writes do
  not reach, as a ``LISTEN`` behind a pooler in transaction mode - fails its
  check, the subscriptions poll, and the first check that passes returns
  them to notifications; one WARNING and one INFO line for it all;
* one check that does not arrive keeps the connection, two in a row replace it;
* a check the pool has no connection to send is skipped: the listener keeps
  its connection and its subscriptions their notifications;
* ``idle_session_timeout`` does not end the listener's session;
* a write announced between a subscription's read and its wait reaches it;
* a write no notification announces - a server of an earlier version - reaches
  its subscription at the listener's next catch-up, one query per interval
  for all the subscriptions and none without them, and a row both announced
  and caught up is delivered once;
* two SDK schemas on one database do not wake each other;
* one notification per write, sent inside its transaction: a write rolled
  back announces nothing, and a write retried announces the attempt that
  commits.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator

import psycopg
import pytest
import pytest_asyncio
from a2a.server.cluster import TaskVersion
from a2a.server.context import ServerCallContext
from a2a.types import (
    Artifact,
    Message,
    Part,
    Role,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from psycopg import sql
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import make_url, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from aion.core.a2a.enums import ArtifactId
from aion.db.postgres.utils import convert_pg_url
from aion.db.settings import db_settings
from aion.server.tasks.stores import postgres_versioned_task_store
from aion.server.tasks.event_stream import (
    MISSED_CHECKS_BEFORE_RECONNECT,
    PostgresTaskEventStream,
    TaskEventsListener,
    task_events_channel,
)

from .postgres_support import POSTGRES_TEST_URL, journal, prepared_database, stores, truncate
from .postgres_support import db_manager as _db_manager

pytestmark = [
    pytest.mark.skipif(not POSTGRES_TEST_URL, reason="POSTGRES_TEST_URL is not set"),
    pytest.mark.asyncio(loop_scope="module"),
]

AGENT = "notify-agent"
CONTEXT = ServerCallContext()
LONG_POLL_S = 30.0
"""A poll interval no test waits out: whatever arrives sooner was woken."""

DELIVERY_BOUND_S = 0.1
"""How soon a woken subscription yields a write it was notified of."""

SETTLE_S = 10.0
"""The longest a test waits for the listener to change mode."""

LOGGER = "aion.server.tasks.event_stream"


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def _database():
    async with prepared_database() as manager:
        yield manager


@pytest_asyncio.fixture(loop_scope="module")
async def versioned(_database):
    await truncate()
    _, store = stores(AGENT)
    return store


def _listener(dsn=None, engine=None, **kwargs) -> TaskEventsListener:
    """A listener with short check and reconnect timings, so a test sees each change in well under a second."""
    timings = dict(
        check_interval_s=0.2,
        check_timeout_s=0.3,
        reconnect_first_delay_s=0.05,
        reconnect_max_delay_s=0.2,
    )
    timings.update(kwargs)
    return TaskEventsListener(engine or _db_manager.get_engine(), dsn or _db_manager.get_dsn, **timings)


@asynccontextmanager
async def _stream(listener: TaskEventsListener, poll_interval_s: float = LONG_POLL_S) -> AsyncIterator[PostgresTaskEventStream]:
    stream = PostgresTaskEventStream(
        _db_manager.get_engine(),
        dsn=_db_manager.get_dsn,
        listener=listener,
        create_table=False,
        poll_interval_s=poll_interval_s,
    )
    stream.start()
    try:
        yield stream
    finally:
        await stream.aclose()


async def _until(condition, timeout: float = SETTLE_S) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


def _task(task_id: str, text: str) -> Task:
    status = TaskStatus(state=TaskState.TASK_STATE_WORKING)
    status.message.CopyFrom(Message(message_id=uuid.uuid4().hex, role=Role.ROLE_AGENT, parts=[Part(text=text)]))
    return Task(id=task_id, context_id="ctx", status=status)


class _Writer:
    """Writes one task through the versioned store, a status event per write."""

    def __init__(self, versioned) -> None:
        self._versioned = versioned
        self.task_id = str(uuid.uuid4())
        self._task: Task | None = None
        self.version = TaskVersion.MISSING

    async def write(self, text: str) -> TaskVersion:
        task = _task(self.task_id, text)
        event = task if self._task is None else TaskStatusUpdateEvent(
            task_id=task.id, context_id=task.context_id, status=task.status
        )
        self.version = await self._versioned.save(
            task, event=event, prev=self._task, prev_version=self.version, context=CONTEXT
        )
        self._task = task
        return self.version


def _text_of(event) -> str:
    return "".join(part.text for part in event.status.message.parts)


class _Follower:
    """A subscription read in the background, each event with the loop time it arrived at."""

    def __init__(self, stream: PostgresTaskEventStream, task_id: str, after: TaskVersion) -> None:
        self.arrived: list[tuple[float, str]] = []
        self._taken = 0
        self._new = asyncio.Event()
        self._task = asyncio.create_task(self._follow(stream, task_id, after))

    async def _follow(self, stream, task_id, after) -> None:
        loop = asyncio.get_running_loop()
        async for versioned_event in stream.subscribe(task_id, after=after):
            self.arrived.append((loop.time(), _text_of(versioned_event.event)))
            self._new.set()

    async def next(self, timeout: float) -> tuple[float, str]:
        """The first event not taken yet, with its arrival time; waits for it up to ``timeout``."""
        async with asyncio.timeout(timeout):
            while len(self.arrived) <= self._taken:
                self._new.clear()
                await self._new.wait()
        self._taken += 1
        return self.arrived[self._taken - 1]

    @property
    def texts(self) -> list[str]:
        return [text for _, text in self.arrived]

    async def aclose(self) -> None:
        self._task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await self._task


async def test_a_write_reaches_a_subscription_without_waiting_for_a_poll(versioned) -> None:
    writer = _Writer(versioned)
    await writer.write("first")
    async with _stream(_listener(check_interval_s=10.0)) as stream:
        await _until(lambda: stream.listener.notifying)
        follower = _Follower(stream, writer.task_id, writer.version)
        try:
            # The subscription has read the journal and is waiting.
            await asyncio.sleep(0.1)
            loop = asyncio.get_running_loop()
            for text in ("second", "third"):
                written_at = loop.time()
                await writer.write(text)
                arrived_at, arrived = await follower.next(timeout=LONG_POLL_S / 2)
                assert arrived == text
                assert arrived_at - written_at < DELIVERY_BOUND_S, (
                    f"{text!r} took {arrived_at - written_at:.3f}s, with a {LONG_POLL_S}s poll interval"
                )
        finally:
            await follower.aclose()
    assert follower.texts == ["second", "third"]


async def _listening(channel: str, dsn: str | None = None) -> list[int]:
    """The backends listening on ``channel`` in the database of ``dsn``, the test database's by default."""
    async with await psycopg.AsyncConnection.connect(dsn or _db_manager.get_dsn(), autocommit=True) as admin:
        cursor = await admin.execute(
            "SELECT pid FROM pg_stat_activity WHERE query = %s AND datname = current_database() ORDER BY pid",
            (f'LISTEN "{channel}"',),
        )
        return [row[0] for row in await cursor.fetchall()]


async def _kill_listeners(channel: str) -> int:
    """Terminate every backend listening on ``channel``, as an operator or a failover would."""
    async with await psycopg.AsyncConnection.connect(convert_pg_url(POSTGRES_TEST_URL, driver=None), autocommit=True) as admin:
        cursor = await admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE query = %s AND pid <> pg_backend_pid()",
            (f'LISTEN "{channel}"',),
        )
        return len(await cursor.fetchall())


async def test_a_killed_listener_falls_back_to_polling_and_misses_nothing(versioned, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    writer = _Writer(versioned)
    await writer.write("first")
    listener = _listener(check_interval_s=10.0, reconnect_first_delay_s=0.5, reconnect_max_delay_s=0.5)
    async with _stream(listener) as stream:
        await _until(lambda: listener.notifying)
        follower = _Follower(stream, writer.task_id, writer.version)
        try:
            await writer.write("before")
            assert (await follower.next(timeout=1))[1] == "before"

            assert await _kill_listeners(task_events_channel()) == 1
            await _until(lambda: not listener.notifying, timeout=2)
            # Announced while nobody listens: lost. Only the read the
            # recovery makes brings it, the poll interval being far longer.
            await writer.write("while disconnected")
            assert listener.notifying is False

            _, arrived = await follower.next(timeout=5)
            assert arrived == "while disconnected"
            assert listener.notifying is True

            await writer.write("after")
            assert (await follower.next(timeout=1))[1] == "after"
        finally:
            await follower.aclose()

    assert follower.texts == ["before", "while disconnected", "after"]
    records = [record for record in caplog.records if record.name == LOGGER]
    warnings = [record for record in records if record.levelno == logging.WARNING]
    infos = [record for record in records if record.levelno == logging.INFO]
    assert len(warnings) == 1 and "connection was lost" in warnings[0].getMessage(), warnings
    assert len(infos) == 1 and "arrive again" in infos[0].getMessage(), infos


@asynccontextmanager
async def _other_database(**settings: str) -> AsyncIterator[str]:
    """A database of its own on the test server: a ``LISTEN`` there hears none of the test database's notifications.

    ``settings`` become the database's defaults for the sessions opened in it.
    """
    admin_url = convert_pg_url(POSTGRES_TEST_URL, driver=None)
    name = f"aion_listener_{uuid.uuid4().hex[:8]}"
    async with await psycopg.AsyncConnection.connect(admin_url, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        for setting, value in settings.items():
            await admin.execute(
                sql.SQL("ALTER DATABASE {} SET {} = {}").format(
                    sql.Identifier(name), sql.Identifier(setting), sql.Literal(value)
                )
            )
    try:
        info = psycopg.conninfo.conninfo_to_dict(admin_url)
        info["dbname"] = name
        yield psycopg.conninfo.make_conninfo(**info)
    finally:
        async with await psycopg.AsyncConnection.connect(admin_url, autocommit=True) as admin:
            await admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


async def test_a_listener_that_receives_nothing_polls_until_a_check_passes(versioned, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    writer = _Writer(versioned)
    await writer.write("first")
    async with _other_database() as elsewhere:
        target = {"dsn": elsewhere}
        listener = _listener(dsn=lambda: target["dsn"])
        async with _stream(listener, poll_interval_s=0.2) as stream:
            follower = _Follower(stream, writer.task_id, writer.version)
            try:
                # The LISTEN is accepted; the checks never arrive.
                await _until(lambda: any(r.levelno == logging.WARNING for r in caplog.records if r.name == LOGGER))
                assert listener.notifying is False
                await writer.write("polled")
                assert (await follower.next(timeout=2))[1] == "polled"
                # Several more checks fail; they are not logged again.
                await asyncio.sleep(1.0)
                assert listener.notifying is False

                target["dsn"] = _db_manager.get_dsn()
                await _until(lambda: listener.notifying)
                await asyncio.sleep(0.3)
                loop = asyncio.get_running_loop()
                written_at = loop.time()
                await writer.write("notified")
                arrived_at, arrived = await follower.next(timeout=1)
                assert arrived == "notified"
                assert arrived_at - written_at < DELIVERY_BOUND_S
            finally:
                await follower.aclose()

    assert follower.texts == ["polled", "notified"]
    records = [record for record in caplog.records if record.name == LOGGER]
    warnings = [record for record in records if record.levelno == logging.WARNING]
    infos = [record for record in records if record.levelno == logging.INFO]
    failed_checks = [record for record in records if "did not arrive" in record.getMessage()]
    assert len(warnings) == 1 and "did not arrive" in warnings[0].getMessage(), warnings
    assert len(failed_checks) > 1, "the test did not see the checks fail more than once"
    assert len(infos) == 1 and "arrive again" in infos[0].getMessage(), infos


async def test_one_missed_check_keeps_the_connection_and_two_in_a_row_replace_it(versioned, caplog) -> None:
    """Behind a pooler in transaction mode every check misses: the listener reconnects after two, not each."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    assert MISSED_CHECKS_BEFORE_RECONNECT == 2
    loop = asyncio.get_running_loop()
    async with _other_database() as elsewhere:
        attempts: list[float] = []

        def dsn() -> str:
            attempts.append(loop.time())
            return elsewhere

        listener = _listener(dsn=dsn, check_interval_s=0.5)
        listener.start()
        try:
            await _until(lambda: any(r.levelno == logging.WARNING for r in caplog.records if r.name == LOGGER))
            await asyncio.sleep(0.3)
            assert len(attempts) == 1, "one check that did not arrive replaced the connection"
            await _until(lambda: len(attempts) == 2, timeout=2)
        finally:
            await listener.aclose()

    # Two checks missed, and the check interval between them.
    assert attempts[1] - attempts[0] >= 0.5 + 2 * 0.3 - 0.05
    gave_up = [r for r in caplog.records if r.name == LOGGER and "2 check notifications in a row" in r.getMessage()]
    assert gave_up and all(r.levelno == logging.DEBUG for r in gave_up)


async def test_a_check_the_pool_cannot_send_is_skipped_and_the_listener_kept(versioned, caplog) -> None:
    """A pool with no connection to spare says nothing of the listener: its connection and its mode stay."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    channel = task_events_channel()
    small = create_async_engine(convert_pg_url(POSTGRES_TEST_URL, driver="psycopg"), pool_size=1, max_overflow=0)
    listener = _listener(engine=small, check_interval_s=0.1, check_timeout_s=0.2)
    writer = _Writer(versioned)
    listener.start()
    try:
        await _until(lambda: listener.notifying)
        listening = await _listening(channel)
        assert len(listening) == 1

        async with small.connect() as held:
            await held.execute(text("SELECT 1"))
            loop = asyncio.get_running_loop()
            full_until = loop.time() + 1.5
            while loop.time() < full_until:
                assert listener.notifying, "a check the pool could not send put the subscriptions on polling"
                await asyncio.sleep(0.02)

            # Still listening: a write wakes its subscription at once.
            wake = listener.watch(writer.task_id)
            wake.arm()
            await writer.write("while the pool is full")
            await asyncio.wait_for(wake.wait(LONG_POLL_S), 1)
            wake.close()

        assert await _listening(channel) == listening
        assert listener.notifying
    finally:
        await listener.aclose()
        await small.dispose()

    records = [record for record in caplog.records if record.name == LOGGER]
    skipped = [record for record in records if "skipped" in record.getMessage()]
    assert len(skipped) > 1, "the test did not see the checks skipped"
    assert all(record.levelno == logging.DEBUG for record in skipped)
    assert not [record for record in records if record.levelno >= logging.WARNING]


async def test_the_listener_outlives_idle_session_timeout(caplog) -> None:
    """PostgreSQL 14+ ends a session idle for ``idle_session_timeout``; the listener's never sends a query."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    async with await psycopg.AsyncConnection.connect(_db_manager.get_dsn()) as probe:
        if probe.info.server_version < 140000:
            pytest.skip("idle_session_timeout exists from PostgreSQL 14")
    channel = task_events_channel()
    async with _other_database(idle_session_timeout="300ms") as elsewhere:
        # Sends its checks on a new connection each, never idle long enough.
        engine = create_async_engine(
            make_url(convert_pg_url(POSTGRES_TEST_URL, driver="psycopg")).set(
                database=psycopg.conninfo.conninfo_to_dict(elsewhere)["dbname"]
            ),
            poolclass=NullPool,
        )
        listener = _listener(dsn=lambda: elsewhere, engine=engine)
        listener.start()
        try:
            await _until(lambda: listener.notifying)
            listening = await _listening(channel, elsewhere)
            assert len(listening) == 1
            loop = asyncio.get_running_loop()
            idle_until = loop.time() + 1.5
            while loop.time() < idle_until:
                assert listener.notifying, "the server ended the listener's idle session"
                await asyncio.sleep(0.02)
            assert await _listening(channel, elsewhere) == listening
        finally:
            await listener.aclose()
            await engine.dispose()

    assert not [r for r in caplog.records if r.name == LOGGER and r.levelno >= logging.WARNING]


class _Rows:
    def __init__(self, rows) -> None:
        self._rows = rows

    def all(self):
        return self._rows


async def test_a_write_announced_between_a_read_and_the_wait_reaches_the_subscription(versioned, monkeypatch) -> None:
    """The subscription's read finds nothing; before it goes on, a write commits and its notification is heard."""
    writer = _Writer(versioned)
    await writer.write("first")
    listener = _listener(check_interval_s=10.0)
    heard = asyncio.Event()
    raced: list[str] = []
    watch = listener.watch

    def watch_and_tell(task_id: str):
        wake = watch(task_id)
        wake_up = wake.wake

        def woken() -> None:
            heard.set()
            wake_up()

        monkeypatch.setattr(wake, "wake", woken)
        return wake

    monkeypatch.setattr(listener, "watch", watch_and_tell)

    async with _stream(listener) as stream:
        sessions = stream._session_maker

        class _RacedSession:
            """The stream's session, whose first read after the subscription watches is followed by a write."""

            async def __aenter__(self):
                self._opened = sessions()
                self._session = await self._opened.__aenter__()
                return self

            async def __aexit__(self, *exc_info):
                return await self._opened.__aexit__(*exc_info)

            async def execute(self, statement, *args, **kwargs):
                result = await self._session.execute(statement, *args, **kwargs)
                if raced or not listener._watching:
                    return result
                rows = result.all()
                assert rows == []
                raced.append(writer.task_id)
                await writer.write("between")
                await asyncio.wait_for(heard.wait(), 1)
                return _Rows(rows)

        monkeypatch.setattr(stream, "_session_maker", _RacedSession)
        await _until(lambda: listener.notifying)
        follower = _Follower(stream, writer.task_id, writer.version)
        try:
            _, arrived = await follower.next(timeout=1)
        finally:
            await follower.aclose()

    assert raced == [writer.task_id]
    assert arrived == "between"


@asynccontextmanager
async def _statements(engine) -> AsyncIterator[list[tuple[str, object]]]:
    """Every statement ``engine`` sends while the block runs, with its parameters."""
    sent: list[tuple[str, object]] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        sent.append((statement, parameters))

    sqlalchemy_event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        yield sent
    finally:
        sqlalchemy_event.remove(engine.sync_engine, "before_cursor_execute", record)


def _checks(sent) -> list:
    return [statement for statement, _ in sent if "pg_notify" in statement]


def _catch_ups(sent) -> list:
    return [parameters for statement, parameters in sent if "unnest" in statement]


async def test_a_write_no_notification_announces_reaches_its_subscription_at_the_next_catch_up(
    versioned, monkeypatch, caplog
) -> None:
    """A server of an earlier version journals without ``pg_notify``, and the checks of this one still pass."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    writer = _Writer(versioned)
    await writer.write("first")
    listener = _listener(check_interval_s=0.3)
    async with _stream(listener) as stream:
        await _until(lambda: listener.notifying)
        follower = _Follower(stream, writer.task_id, writer.version)
        try:
            await writer.write("announced")
            assert (await follower.next(timeout=1))[1] == "announced"

            monkeypatch.setattr(postgres_versioned_task_store, "task_events_channel", lambda: "aion-test.unheard")
            loop = asyncio.get_running_loop()
            written_at = loop.time()
            await writer.write("from an older server")
            arrived_at, arrived = await follower.next(timeout=3)
            assert arrived == "from an older server"
            assert arrived_at - written_at < 1.0, f"caught up after {arrived_at - written_at:.3f}s, every 0.3s"
            assert listener.notifying
        finally:
            await follower.aclose()

    assert follower.texts == ["announced", "from an older server"]
    assert not [r for r in caplog.records if r.name == LOGGER and r.levelno >= logging.WARNING]


async def test_one_catch_up_query_per_interval_whatever_the_number_of_subscriptions(versioned) -> None:
    own = create_async_engine(convert_pg_url(POSTGRES_TEST_URL, driver="psycopg"), pool_size=2, max_overflow=0)
    listener = _listener(engine=own, check_interval_s=0.1)
    writers = [_Writer(versioned) for _ in range(5)]
    for writer in writers:
        await writer.write("first")
    try:
        async with _stream(listener) as stream:
            await _until(lambda: listener.notifying)
            followers = [_Follower(stream, writer.task_id, writer.version) for writer in writers]
            followers += [_Follower(stream, writer.task_id, writer.version) for writer in writers]
            try:
                await asyncio.sleep(0.15)
                async with _statements(own) as sent:
                    await asyncio.sleep(1.0)
            finally:
                for follower in followers:
                    await follower.aclose()
    finally:
        await own.dispose()

    checks, catch_ups = _checks(sent), _catch_ups(sent)
    assert len(checks) >= 5, sent
    assert abs(len(catch_ups) - len(checks)) <= 1, f"{len(catch_ups)} catch-up queries for {len(checks)} checks"
    assert all(sorted(parameters["ids"]) == sorted(w.task_id for w in writers) for parameters in catch_ups)


async def test_no_catch_up_query_without_subscriptions() -> None:
    own = create_async_engine(convert_pg_url(POSTGRES_TEST_URL, driver="psycopg"), pool_size=2, max_overflow=0)
    listener = _listener(engine=own, check_interval_s=0.1)
    listener.start()
    try:
        await _until(lambda: listener.notifying)
        async with _statements(own) as sent:
            await asyncio.sleep(0.8)
    finally:
        await listener.aclose()
        await own.dispose()

    assert len(_checks(sent)) >= 4, sent
    assert _catch_ups(sent) == []


async def test_a_row_both_announced_and_caught_up_is_delivered_once(versioned) -> None:
    writer = _Writer(versioned)
    await writer.write("first")
    listener = _listener(check_interval_s=0.05)
    async with _stream(listener) as stream:
        await _until(lambda: listener.notifying)
        subscription = stream.subscribe(writer.task_id, after=writer.version)
        try:
            await writer.write("a")
            assert _text_of((await asyncio.wait_for(anext(subscription), 1)).event) == "a"

            # The subscription holds "a" at its yield, its last read before
            # "b": the notification of "b" wakes it, and so does every
            # catch-up until it reads again.
            async with _statements(_db_manager.get_engine()) as sent:
                await writer.write("b")
                await _until(lambda: len(_catch_ups(sent)) >= 2)
            assert _text_of((await asyncio.wait_for(anext(subscription), 1)).event) == "b"
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(anext(subscription), 0.5)
        finally:
            await subscription.aclose()


def _channel_with_prefix(prefix: str):
    """The channel of the deployment with ``prefix``, as ``task_events_channel`` names it there."""

    def channel() -> str:
        configured = db_settings.schema_prefix
        db_settings.schema_prefix = prefix
        try:
            return task_events_channel()
        finally:
            db_settings.schema_prefix = configured

    return channel


async def test_two_sdk_schemas_on_one_database_do_not_wake_each_other(versioned) -> None:
    ours = _listener(check_interval_s=10.0)
    theirs = _listener(check_interval_s=10.0, channel=_channel_with_prefix("Tenant-B"))
    assert _channel_with_prefix("Tenant-B")() == "Tenant-B_aion.events" != task_events_channel()
    writer = _Writer(versioned)
    for listener in (ours, theirs):
        listener.start()
    try:
        await _until(lambda: ours.notifying and theirs.notifying)
        here, there = ours.watch(writer.task_id), theirs.watch(writer.task_id)
        for wake in (here, there):
            wake.arm()

        await writer.write("first")

        await asyncio.wait_for(here.wait(LONG_POLL_S), 1)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(there.wait(LONG_POLL_S), 0.5)
        here.close()
        there.close()
    finally:
        for listener in (ours, theirs):
            await listener.aclose()


@asynccontextmanager
async def _raw_listener(channel: str) -> AsyncIterator[psycopg.AsyncConnection]:
    async with await psycopg.AsyncConnection.connect(_db_manager.get_dsn(), autocommit=True) as connection:
        await connection.execute(sql.SQL("LISTEN {}").format(sql.Identifier(channel)))
        yield connection


async def _notifications(connection: psycopg.AsyncConnection, seconds: float) -> list[tuple[str, str]]:
    """What ``connection`` was sent within ``seconds``, read with a query since psycopg 3.1's notifies() has no timeout."""
    await asyncio.sleep(seconds)
    received: list[tuple[str, str]] = []
    connection.add_notify_handler(lambda notify: received.append((notify.channel, notify.payload)))
    await connection.execute("SELECT 1")
    return received


async def _write_a_section_and_a_status(versioned, writer: _Writer) -> None:
    """A chunk that leaves its section open, then a status: one write that journals two events."""
    chunk = TaskArtifactUpdateEvent(
        task_id=writer.task_id,
        context_id="ctx",
        artifact=Artifact(artifact_id=ArtifactId.STREAM_DELTA.value, parts=[Part(text="an answer")]),
    )
    task = _task(writer.task_id, "streaming")
    task.artifacts.append(chunk.artifact)
    prev = _task(writer.task_id, "first")
    assert await versioned.save(task, event=chunk, prev=prev, prev_version=writer.version, context=CONTEXT) == writer.version
    status = TaskStatusUpdateEvent(task_id=task.id, context_id=task.context_id, status=task.status)
    writer.version = await versioned.save(task, event=status, prev=task, prev_version=writer.version, context=CONTEXT)


async def test_one_notification_per_write_and_none_for_a_write_rolled_back(versioned) -> None:
    channel = task_events_channel()
    writer = _Writer(versioned)
    statements: list[str] = []

    def count_notifies(conn, cursor, statement, parameters, context, executemany) -> None:
        if "pg_notify" in statement:
            statements.append(statement)

    engine = _db_manager.get_engine().sync_engine
    sqlalchemy_event.listen(engine, "before_cursor_execute", count_notifies)
    try:
        async with _raw_listener(channel) as connection:
            await writer.write("first")
            assert await _notifications(connection, 0.3) == [(channel, writer.task_id)]
            assert len(statements) == 1

            await _write_a_section_and_a_status(versioned, writer)
            assert len(await journal(writer.task_id)) == 3
            assert await _notifications(connection, 0.3) == [(channel, writer.task_id)]
            assert len(statements) == 2

            def refuse_commit(session) -> None:
                raise RuntimeError("the commit is refused")

            sqlalchemy_event.listen(Session, "before_commit", refuse_commit)
            try:
                with pytest.raises(RuntimeError, match="refused"):
                    await writer.write("rolled back")
            finally:
                sqlalchemy_event.remove(Session, "before_commit", refuse_commit)
            assert len(statements) == 3, "the write rolled back did not send its notification"
            assert await _notifications(connection, 0.3) == []
            assert len(await journal(writer.task_id)) == 3
    finally:
        sqlalchemy_event.remove(engine, "before_cursor_execute", count_notifies)


async def test_a_retried_write_announces_the_attempt_that_commits(versioned) -> None:
    channel = task_events_channel()
    writer = _Writer(versioned)
    statements: list[str] = []
    refused: list[bool] = []

    def count_notifies(conn, cursor, statement, parameters, context, executemany) -> None:
        if "pg_notify" in statement:
            statements.append(statement)

    def refuse_the_first_commit(session) -> None:
        if not refused:
            refused.append(True)
            raise OperationalError("COMMIT", None, Exception("server closed the connection unexpectedly"))

    engine = _db_manager.get_engine().sync_engine
    sqlalchemy_event.listen(engine, "before_cursor_execute", count_notifies)
    try:
        async with _raw_listener(channel) as connection:
            await writer.write("first")
            assert await _notifications(connection, 0.3) == [(channel, writer.task_id)]

            sqlalchemy_event.listen(Session, "before_commit", refuse_the_first_commit)
            try:
                await writer.write("retried")
            finally:
                sqlalchemy_event.remove(Session, "before_commit", refuse_the_first_commit)

            assert refused == [True], "the write was not retried"
            assert len(statements) == 3, "each attempt of the retried write sends its notification"
            assert await _notifications(connection, 0.3) == [(channel, writer.task_id)]
            assert len(await journal(writer.task_id)) == 2
    finally:
        sqlalchemy_event.remove(engine, "before_cursor_execute", count_notifies)
