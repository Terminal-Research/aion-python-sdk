"""A task's journal followed by subscriptions that PostgreSQL wakes.

In a2a-sdk's cluster mode a task's events reach the other servers through a
``TaskEventStream``. a2a-sdk's ``DatabaseTaskEventStream`` reads them from the
``task_events`` journal and, whenever a read finds nothing new, sleeps for its
poll interval (0.5 s) before the next one. ``PostgresTaskEventStream`` is that
stream with the sleep replaced by a wait for PostgreSQL to announce a write:

* ``PostgresVersionedTaskStore`` sends ``pg_notify(<channel>, <task id>)`` in
  the transaction of every write that journals an event. PostgreSQL delivers
  it once that transaction commits, and never when it rolls back.
* One ``TaskEventsListener`` per stream - one per server process - holds a
  connection of its own outside the pool, ``LISTEN``s on the channel and wakes
  the subscriptions of the task each notification names. A woken subscription
  reads the journal as a2a-sdk's does.

PostgreSQL loses the notifications sent while the listener is disconnected,
and behind a pooler in transaction mode (PgBouncer) a ``LISTEN`` is accepted
and nothing ever arrives. So the listener checks itself every
``CHECK_INTERVAL_SECONDS``: it sends a notification of its own through the
engine the store writes with and, once that has committed, waits
``CHECK_TIMEOUT_SECONDS`` for it to arrive. While the checks pass the
subscriptions wait for notifications only. A check whose notification does not
arrive, or a listener connection that drops, puts every subscription of the
server back on reading the journal every poll interval, logged as one WARNING.
The listener keeps its connection and goes on checking; it reconnects, with a
bounded backoff, only when the connection drops or after
``MISSED_CHECKS_BEFORE_RECONNECT`` checks in a row did not arrive. The first
check that passes again returns the subscriptions to notifications, logged as
one INFO. Each subscription reads the journal once on every such change, so
nothing written meanwhile waits for the next write. A check that cannot be sent
within ``CHECK_TIMEOUT_SECONDS`` - a pool with no connection to spare, a
database slow to commit - says nothing of the listener: it is skipped, and the
connection and the subscriptions' mode stay as they are.

A write announces itself only from a server of this version: during a rolling
upgrade a server of an earlier version journals without a notification, and
the checks still pass. So at every check interval the listener also catches
up: one read through the engine asks the journal for the last row of every
task this server has subscriptions to (``CATCH_UP_IDS_PER_QUERY`` tasks per
query), and wakes the subscriptions whose task has a row past their last read.
Such a write reaches a subscription within about the check interval. The
catch-up reads nothing while there are no subscriptions, and a catch-up read
that fails or is slow is retried at the next interval, changing nothing else.

PostgreSQL 14 and later end a session idle for ``idle_session_timeout``, and
the listener's connection never sends a query once it listens, so the listener
switches that timeout off for its own session.

The channel belongs to the deployment's SDK schema (:func:`task_events_channel`),
so deployments that share a database do not wake each other.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import enum
import logging
import uuid
from collections.abc import AsyncGenerator, Callable

import psycopg
from a2a.server.cluster import DatabaseTaskEventStream, TaskVersion, VersionedEvent
from a2a.server.cluster.database_event_stream import stream_response_to_event
from a2a.server.context import ServerCallContext
from a2a.server.models import TaskEventModel
from a2a.types.a2a_pb2 import StreamResponse
from psycopg import pq
from sqlalchemy import Select, String, and_, bindparam, func, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine

from aion.db.schema_names import quote_identifier, sdk_schema

__all__ = [
    "CATCH_UP_IDS_PER_QUERY",
    "CHECK_INTERVAL_SECONDS",
    "CHECK_TIMEOUT_SECONDS",
    "MISSED_CHECKS_BEFORE_RECONNECT",
    "PostgresTaskEventStream",
    "RECONNECT_MAX_DELAY_SECONDS",
    "TaskEventsListener",
    "task_events_channel",
]

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 10.0
"""How often the listener checks that the notifications it is sent arrive."""

CHECK_TIMEOUT_SECONDS = 5.0
"""How long a check's notification may take to arrive once it has committed.

Sending it may take as long; a check not sent by then is skipped.
"""

MISSED_CHECKS_BEFORE_RECONNECT = 2
"""How many checks in a row that were sent and did not arrive make the listener connect again."""

CATCH_UP_IDS_PER_QUERY = 1000
"""The most tasks one catch-up query asks about; subscriptions to more tasks take more queries."""

RECONNECT_FIRST_DELAY_SECONDS = 0.5
"""The pause before the first attempt to connect the listener again."""

RECONNECT_MAX_DELAY_SECONDS = 10.0
"""The longest pause between two attempts; each failed attempt doubles the pause up to it."""

CONNECT_TIMEOUT_SECONDS = 10.0
"""How long one attempt to open the listener connection may take."""

_CHANNEL_SUFFIX = ".events"
"""Behind the SDK schema's name, the channel's: ``aion.events``.

The longest schema the SDK accepts is 53 characters (a 48-character prefix
and ``_aion``), so a channel stays within PostgreSQL's 63 bytes, the most a
``LISTEN`` keeps: it would cut a longer name short without an error.
"""

_CHECK_PAYLOAD_PREFIX = "aion-listener-check:"
"""The start of a check's payload; a task's payload is its id, a UUID."""

_IDLE_SESSION_TIMEOUT_SINCE = 140000
"""The first server version, as libpq reports it, with ``idle_session_timeout``."""


def task_events_channel() -> str:
    """The channel the writes of the configured deployment's task journal are announced on.

    ``<SDK schema>.events``: ``aion.events``, or ``support_aion.events`` with
    ``POSTGRES_SCHEMA_PREFIX=support``. Taken from the configured schema at the
    moment it is used, like every schema name; ``pg_notify`` takes it as it is,
    and ``LISTEN`` takes it as a quoted identifier, so its case is kept.
    """
    return sdk_schema() + _CHANNEL_SUFFIX


class _State(enum.Enum):
    STARTING = "starting"
    NOTIFYING = "notifying"
    POLLING = "polling"


class _Check(enum.Enum):
    """What a check of the listener found."""

    ARRIVED = "arrived"
    """The notification was sent and arrived in time: the listener hears the writes."""

    MISSED = "missed"
    """The notification was sent and did not arrive in time."""

    SKIPPED = "skipped"
    """The notification could not be sent in time: nothing learned about the listener."""

    LOST = "lost"
    """The listener connection dropped."""


def _session_statements(channel: str, server_version: int) -> list[str]:
    """What the listener runs on its connection once connected to a server of ``server_version``.

    ``idle_session_timeout`` exists from PostgreSQL 14 on; setting it on an
    older server would fail. It is set on the session rather than in the
    connection's ``options``, which carry the deployment's search path.
    """
    statements = []
    if server_version >= _IDLE_SESSION_TIMEOUT_SINCE:
        statements.append("SET idle_session_timeout = 0")
    statements.append(f"LISTEN {quote_identifier(channel)}")
    return statements


class TaskWake:
    """What wakes one subscription: a write of its task, or the listener changing mode.

    The subscription arms it before each read of the journal and waits on it
    after a read that found nothing. A write committed after the arming wakes
    it even when it lands before the wait starts, so no write is missed
    between the read and the wait.
    """

    def __init__(self, listener: "TaskEventsListener", task_id: str) -> None:
        self._listener = listener
        self.task_id = task_id
        self.cursor: int | None = None
        """The ``seq`` of the last journal row the subscription read, kept by the subscription.

        The listener's catch-up wakes the subscription when the journal holds
        a row of its task past it; a wake without a cursor is not caught up.
        """
        self._event = asyncio.Event()

    def arm(self) -> None:
        """Forget earlier wakes: what they announced is visible to the read that follows."""
        self._event.clear()

    def wake(self) -> None:
        self._event.set()

    async def wait(self, poll_interval_s: float) -> None:
        """Wait until woken while notifications arrive; at most ``poll_interval_s`` otherwise."""
        if self._listener.notifying:
            await self._event.wait()
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._event.wait(), poll_interval_s)

    def close(self) -> None:
        """Stop waking this subscription."""
        self._listener._unwatch(self)


class TaskEventsListener:
    """The process's ``LISTEN`` on the channel of the task journal, its self-check and its catch-up.

    The listener runs as a background task on the event loop that starts it
    (:meth:`start`, and every subscription); :meth:`aclose` stops it. It reads
    the notifications from the connection's socket directly - libpq's
    ``PQconsumeInput`` and ``PQnotifies`` when the socket is readable - rather
    than through ``AsyncConnection.notifies()``: before psycopg 3.2 that
    generator has no timeout, and cancelling it waits for one more
    notification.

    Args:
        engine: The engine the store writes with; a check is sent through it.
        dsn: Gives the connection string of the database, read on every
            connection attempt.
        channel: Gives the channel to listen on.
        check_interval_s: How often a check runs while the connection is up.
        check_timeout_s: How long a check's notification may take to arrive
            once it has committed, and how long sending it may take before the
            check is skipped.
        reconnect_first_delay_s: The pause before the first reconnection.
        reconnect_max_delay_s: The longest pause between reconnections.
        poll_interval_s: The poll interval the subscriptions fall back to,
            for the log lines.
        events: The journal's model, for the catch-up read.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        dsn: Callable[[], str],
        *,
        channel: Callable[[], str] = task_events_channel,
        check_interval_s: float = CHECK_INTERVAL_SECONDS,
        check_timeout_s: float = CHECK_TIMEOUT_SECONDS,
        reconnect_first_delay_s: float = RECONNECT_FIRST_DELAY_SECONDS,
        reconnect_max_delay_s: float = RECONNECT_MAX_DELAY_SECONDS,
        poll_interval_s: float = 0.5,
        events: type[TaskEventModel] = TaskEventModel,
    ) -> None:
        self._engine = engine
        self._latest_rows = _latest_rows_statement(events)
        self._dsn = dsn
        self._channel = channel
        self._check_interval_s = check_interval_s
        self._check_timeout_s = check_timeout_s
        self._reconnect_first_delay_s = reconnect_first_delay_s
        self._reconnect_max_delay_s = reconnect_max_delay_s
        self._poll_interval_s = poll_interval_s

        self._state = _State.STARTING
        self._watching: dict[str, set[TaskWake]] = {}
        self._checks: dict[str, asyncio.Future[bool]] = {}
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._runner: asyncio.Task | None = None
        self._connection: psycopg.AsyncConnection | None = None
        self._fileno: int | None = None
        self._lost: asyncio.Event | None = None

    @property
    def notifying(self) -> bool:
        """Whether the last check passed on a connection that is still up: subscriptions need not poll."""
        return self._state is _State.NOTIFYING

    def start(self) -> None:
        """Run the listener on the running event loop, unless it already runs there.

        Also undoes :meth:`aclose`.
        """
        loop = asyncio.get_running_loop()
        self._closed = False
        if self._runner is not None and not self._runner.done() and self._loop is loop:
            return
        # Whatever ran on another loop is gone with it.
        self._connection = None
        self._fileno = None
        self._loop = loop
        self._change(_State.STARTING)
        # A context of its own: the listener outlives the request whose
        # subscription may have started it, and belongs to none.
        self._runner = loop.create_task(self._run(), name="task-events-listener", context=contextvars.Context())

    async def aclose(self) -> None:
        """Stop listening and close the connection; the subscriptions left read the journal every poll interval."""
        self._closed = True
        runner, self._runner = self._runner, None
        if runner is not None and not runner.done():
            runner.cancel()
            # Waits for the runner without taking its outcome, so a cancel of
            # this call - a shutdown out of time - still reaches the caller.
            await asyncio.wait({runner})
        await self._disconnect()
        self._change(_State.STARTING)

    def watch(self, task_id: str) -> TaskWake:
        """A wake for a new subscription of ``task_id``; starts the listener unless it was closed."""
        if not self._closed:
            self.start()
        wake = TaskWake(self, task_id)
        self._watching.setdefault(task_id, set()).add(wake)
        return wake

    def _unwatch(self, wake: TaskWake) -> None:
        wakes = self._watching.get(wake.task_id)
        if wakes is None:
            return
        wakes.discard(wake)
        if not wakes:
            del self._watching[wake.task_id]

    async def _run(self) -> None:
        try:
            await self._serve()
        except Exception:
            logger.exception("The task events listener stopped")
        finally:
            # However it stops - an error, :meth:`aclose`, its loop cancelling
            # it - nothing wakes the subscriptions any more: they poll, and the
            # next subscription starts the listener again.
            self._change(_State.POLLING)
            await self._disconnect()

    async def _serve(self) -> None:
        """Connect, check, and connect again after each loss, for as long as the listener runs."""
        failures = 0
        while True:
            try:
                await self._connect()
            except Exception as error:
                self._fall_back(f"cannot listen: {_describe(error)}")
            else:
                reason = await self._follow()
                if self.notifying:
                    failures = 0
                self._fall_back(reason)
                await self._disconnect()
            failures += 1
            await asyncio.sleep(
                min(self._reconnect_max_delay_s, self._reconnect_first_delay_s * 2 ** (failures - 1))
            )

    async def _follow(self) -> str:
        """Check the connection and catch up now and every check interval; return why the connection is given up.

        A check that arrives puts the subscriptions on notifications; one
        that does not puts them on polling and keeps the connection, unless
        ``MISSED_CHECKS_BEFORE_RECONNECT`` checks in a row did not arrive. A
        skipped check changes nothing.
        """
        assert self._lost is not None
        missed = 0
        while True:
            found = await self._check()
            if found is _Check.LOST:
                return "the listener connection was lost"
            if found is _Check.ARRIVED:
                missed = 0
                self._change(_State.NOTIFYING)
            elif found is _Check.MISSED:
                missed += 1
                if missed >= MISSED_CHECKS_BEFORE_RECONNECT:
                    return f"{missed} check notifications in a row did not arrive within {self._check_timeout_s:g}s"
                self._fall_back(f"a check notification did not arrive within {self._check_timeout_s:g}s")
            await self._catch_up()
            try:
                await asyncio.wait_for(self._lost.wait(), self._check_interval_s)
            except TimeoutError:
                continue
            return "the listener connection was lost"

    async def _connect(self) -> None:
        loop = asyncio.get_running_loop()
        self._lost = asyncio.Event()
        connection = await asyncio.wait_for(
            psycopg.AsyncConnection.connect(self._dsn(), autocommit=True),
            CONNECT_TIMEOUT_SECONDS,
        )
        try:
            for statement in _session_statements(self._channel(), connection.info.server_version):
                await connection.execute(statement)
            fileno = connection.fileno()
            loop.add_reader(fileno, self._read)
        except BaseException:
            await connection.close()
            raise
        self._connection = connection
        self._fileno = fileno

    async def _disconnect(self) -> None:
        connection, self._connection = self._connection, None
        fileno, self._fileno = self._fileno, None
        if fileno is not None and self._loop is not None and not self._loop.is_closed():
            self._loop.remove_reader(fileno)
        if connection is not None:
            with contextlib.suppress(Exception):
                await connection.close()

    def _read(self) -> None:
        """Take every notification the socket brought; note a connection that is gone."""
        connection = self._connection
        if connection is None:
            return
        pgconn = connection.pgconn
        try:
            pgconn.consume_input()
            encoding = connection.info.encoding
            while (notify := pgconn.notifies()) is not None:
                self._receive(notify.extra.decode(encoding, "replace"))
        except Exception:
            # psycopg's OperationalError for a connection the server closed;
            # anything else would only come back on the next readable socket.
            self._connection_lost()
            return
        if pgconn.status != pq.ConnStatus.OK:
            self._connection_lost()

    def _connection_lost(self) -> None:
        if self._fileno is not None and self._loop is not None:
            self._loop.remove_reader(self._fileno)
            self._fileno = None
        if self._lost is not None:
            self._lost.set()
        for arrived in self._checks.values():
            if not arrived.done():
                arrived.set_result(False)

    def _receive(self, payload: str) -> None:
        arrived = self._checks.get(payload)
        if arrived is not None:
            if not arrived.done():
                arrived.set_result(True)
            return
        for wake in self._watching.get(payload, ()):
            wake.wake()

    async def _check(self) -> _Check:
        """Send a notification through the engine, then wait for it on the listener connection.

        Only the wait that starts once the notification has committed is held
        against the listener. Sending goes through the pool the store writes
        with, and a send that fails or takes longer than ``check_timeout_s``
        - no connection to spare, a slow commit - is a skipped check.
        """
        loop = asyncio.get_running_loop()
        payload = f"{_CHECK_PAYLOAD_PREFIX}{uuid.uuid4().hex}"
        arrived: asyncio.Future[bool] = loop.create_future()
        self._checks[payload] = arrived
        try:
            try:
                async with asyncio.timeout(self._check_timeout_s):
                    async with self._engine.begin() as connection:
                        await connection.execute(select(func.pg_notify(self._channel(), payload)))
            except TimeoutError:
                logger.debug(
                    "The task events listener's check was not sent within %gs: skipped", self._check_timeout_s
                )
                return _Check.SKIPPED
            except Exception as error:
                logger.debug("Could not send the task events listener's check (%s): skipped", _describe(error))
                return _Check.SKIPPED
            try:
                heard = await asyncio.wait_for(arrived, self._check_timeout_s)
            except TimeoutError:
                return _Check.MISSED
            return _Check.ARRIVED if heard else _Check.LOST
        finally:
            del self._checks[payload]

    async def _catch_up(self) -> None:
        """Wake the subscriptions whose task's journal holds a row past their last read.

        For the writes no notification announced: those of a server of an
        earlier version. One query per ``CATCH_UP_IDS_PER_QUERY`` tasks with
        subscriptions, none without; it asks for the last row whatever its
        owner, so a subscription filtered to another owner is at most woken
        for a read that finds nothing. A read that fails or takes longer
        than ``check_timeout_s`` waits for the next interval.
        """
        task_ids = [
            task_id
            for task_id, wakes in self._watching.items()
            if any(wake.cursor is not None for wake in wakes)
        ]
        if not task_ids:
            return
        try:
            async with asyncio.timeout(self._check_timeout_s):
                async with self._engine.connect() as connection:
                    for start in range(0, len(task_ids), CATCH_UP_IDS_PER_QUERY):
                        chunk = task_ids[start:start + CATCH_UP_IDS_PER_QUERY]
                        rows = (await connection.execute(self._latest_rows, {"ids": chunk})).all()
                        for task_id, seq in rows:
                            self._wake_behind(task_id, seq)
        except Exception as error:
            logger.debug(
                "Could not read the task journal to catch subscriptions up (%s): next in %gs",
                _describe(error),
                self._check_interval_s,
            )

    def _wake_behind(self, task_id: str, seq: int | None) -> None:
        """Wake the subscriptions of ``task_id`` whose last read is before ``seq``."""
        if seq is None:
            return
        for wake in self._watching.get(task_id, ()):
            if wake.cursor is not None and wake.cursor < seq:
                wake.wake()

    def _fall_back(self, reason: str) -> None:
        if self._state is _State.POLLING:
            logger.debug("Task event notifications still not arriving: %s", reason)
            return
        logger.warning(
            "PostgreSQL notifications of task events are not arriving (%s): every subscription "
            "on this server reads the task journal every %gs until they do",
            reason,
            self._poll_interval_s,
        )
        self._change(_State.POLLING)

    def _change(self, state: _State) -> None:
        """Enter ``state``; every subscription is woken to read the journal once and wait anew."""
        if self._state is state:
            return
        previous, self._state = self._state, state
        if state is _State.NOTIFYING:
            if previous is _State.POLLING:
                logger.info(
                    "PostgreSQL notifications of task events arrive again: subscriptions on this "
                    "server wait for them instead of reading the task journal every %gs",
                    self._poll_interval_s,
                )
            else:
                logger.debug("Listening for task events on channel %s", self._channel())
        for wakes in self._watching.values():
            for wake in wakes:
                wake.wake()


def _latest_rows_statement(events: type[TaskEventModel]) -> Select:
    """Each task id of the ``ids`` parameter with the ``seq`` of its last journal row, or ``None``.

    One backward step of the ``(task_id, seq)`` index per task, rather than
    every row of the task, as a ``max(seq) ... GROUP BY`` would read.
    """
    ids = func.unnest(bindparam("ids", type_=ARRAY(String))).table_valued("task_id").render_derived()
    last = (
        select(events.seq)
        .where(events.task_id == ids.c.task_id)
        .order_by(events.seq.desc())
        .limit(1)
        .scalar_subquery()
    )
    return select(ids.c.task_id, last)


def _describe(error: BaseException) -> str:
    text = str(error).strip()
    return f"{type(error).__name__}: {text}" if text else type(error).__name__


class PostgresTaskEventStream(DatabaseTaskEventStream):
    """a2a-sdk's ``DatabaseTaskEventStream``, woken by PostgreSQL instead of sleeping.

    It reads the journal as the base class does; only the wait after a read
    that found nothing differs: until the listener's next wake while
    notifications arrive, and the base class's poll interval while they do
    not (see the module docstring). ``publish`` stays the base class's no-op:
    the store journals and announces every event in the transaction of its
    write.

    Args:
        engine: The engine the journal is read with, and the store writes with.
        dsn: Gives the database's connection string for the listener's own
            connection.
        listener: The listener to wait on; one of its own over ``engine`` and
            ``dsn`` by default.
        **kwargs: ``DatabaseTaskEventStream``'s other arguments.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        dsn: Callable[[], str],
        listener: TaskEventsListener | None = None,
        **kwargs,
    ) -> None:
        super().__init__(engine, **kwargs)
        self._listener = listener or TaskEventsListener(
            engine, dsn, poll_interval_s=self._poll_interval_s, events=self._event_model
        )

    @property
    def listener(self) -> TaskEventsListener:
        return self._listener

    def start(self) -> None:
        """Start the listener on the running event loop; a subscription starts it too."""
        self._listener.start()

    async def aclose(self) -> None:
        """Stop the listener; subscriptions still open read the journal every poll interval."""
        await self._listener.aclose()

    async def subscribe(  # type: ignore[override]
        self,
        task_id: str,
        *,
        after: TaskVersion,
        context: ServerCallContext | None = None,
    ) -> AsyncGenerator[VersionedEvent, None]:
        """Yield the journal's events of ``task_id`` newer than ``after``.

        The body of ``DatabaseTaskEventStream.subscribe`` (a2a-sdk 1.4.1) with
        the wake armed before each read and awaited after a read that found
        nothing, where the base class sleeps its poll interval, and the
        position of the last row read kept on the wake for the listener's
        catch-up. ``tests/unit/server/test_sdk_override_parity.py`` notices a
        release that changes the base body.
        """
        await self._ensure_initialized()
        owner = (
            self.owner_resolver(context or ServerCallContext())
            if self.owner_resolver is not None
            else None
        )
        async with self._session_maker() as session:
            cursor = await self._seq_at_or_before_version(session, task_id, after, owner)

        wake = self._listener.watch(task_id)
        wake.cursor = cursor
        try:
            while True:
                wake.arm()
                try:
                    async with self._session_maker() as session:
                        conditions = [
                            self._event_model.task_id == task_id,
                            self._event_model.seq > cursor,
                        ]
                        if owner is not None:
                            conditions.append(self._event_model.owner == owner)
                        stmt = (
                            select(
                                self._event_model.seq,
                                self._event_model.task_version,
                                self._event_model.event_data,
                            )
                            .where(and_(*conditions))
                            .order_by(self._event_model.seq.asc())
                        )
                        rows = (await session.execute(stmt)).all()
                except OperationalError:
                    logger.debug(
                        "Transient DB error polling events for %s; retrying",
                        task_id,
                        exc_info=True,
                    )
                    await asyncio.sleep(self._poll_interval_s)
                    continue

                for row in rows:
                    seq, task_version, event_data = row[0], row[1], row[2]
                    cursor = seq
                    wake.cursor = seq
                    version = TaskVersion(task_version)
                    if not version.is_after(after):
                        continue
                    response = StreamResponse()
                    response.ParseFromString(event_data)
                    yield VersionedEvent(
                        event=stream_response_to_event(response),
                        version=version,
                    )

                if not rows:
                    await wake.wait(self._poll_interval_s)
        finally:
            wake.close()
