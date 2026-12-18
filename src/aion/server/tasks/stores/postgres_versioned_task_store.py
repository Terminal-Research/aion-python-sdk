"""a2a-sdk's ``VersionedTaskStore`` over the Aion task schema."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from a2a.server.cluster.task_store import (
    ConcurrentTaskModificationError,
    StoredTask,
    VersionedTaskStore,
)
from a2a.server.cluster.version import TaskVersion
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue import Event
from a2a.server.models import TaskEventModel, TaskVersionModel
from a2a.types import Artifact, Task, TaskArtifactUpdateEvent, TaskStatusUpdateEvent
from a2a.types import a2a_pb2
from a2a.utils.proto_utils import to_stream_response
from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from aion.core.a2a.enums import ArtifactId
from aion.db.postgres.manager import db_manager
from aion.db.postgres.repositories import TasksRepository
from aion.server.a2a.constants import ACTIVE_TASK_STATES, TERMINAL_TASK_STATES
from aion.server.files.a2a import strip_inline_file_content
from ..event_stream import task_events_channel
from .postgres_task_store import PostgresTaskStore

_MAX_ATTEMPTS = 5
_RETRY_DELAY_S = 0.02
# Deadlock and serialization failure. psycopg reports these as a generic
# DBAPIError rather than OperationalError.
_TRANSIENT_ERROR_CODES = frozenset({"40P01", "40001"})

_ANSWER = ArtifactId.STREAM_DELTA.value
_THOUGHTS = ArtifactId.THINKING_DELTA.value

SECTION_ARTIFACT_IDS = frozenset({_ANSWER, _THOUGHTS})
"""The artifacts whose chunks are written once per section rather than once per chunk."""

MAX_OPEN_SECTION_TASKS = 10_000
"""The tasks whose open sections the store keeps in mind at most.

An entry goes when its section is written, and with the task's conflict or
deletion; this bound only stops entries of tasks that are never written
again from piling up. Forgetting a live task's entry costs only journal
events, never the task, which its next write writes whole: the next chunk
notes the section again, and a written chunk of ``aion:stream-delta`` is
journaled with its section whole in any case; but thoughts noted again
journal only what came after, and a section a status ends right after the
entry went is not journaled.
"""


@dataclass
class _OpenSection:
    """An artifact whose chunks the task manager applied and this store did not write."""

    envelope: TaskArtifactUpdateEvent
    """The first of those chunks without its artifact: the envelope of the section's journal event."""

    journaled_parts: int | None
    """How many of the artifact's parts the journal holds; None when the section starts the artifact over."""

    carried: Artifact | None = None
    """The artifact as it was before a write that met a version conflict, for the writer's reload."""


def _is_transient(error: DBAPIError) -> bool:
    """Whether ``error`` is database contention that is safe to retry."""
    return (
        isinstance(error, OperationalError)
        or getattr(error.orig, "sqlstate", None) in _TRANSIENT_ERROR_CODES
    )


def _envelope(chunk: TaskArtifactUpdateEvent) -> TaskArtifactUpdateEvent:
    """``chunk`` without its artifact."""
    envelope = TaskArtifactUpdateEvent()
    envelope.CopyFrom(chunk)
    envelope.ClearField("artifact")
    return envelope


def _section_event(
        envelope: TaskArtifactUpdateEvent,
        artifact: Artifact,
        section: _OpenSection | None,
        *,
        last_chunk: bool,
) -> TaskArtifactUpdateEvent | None:
    """The event that journals a section of ``artifact`` in ``envelope``.

    The section whole, starting the artifact over, unless the journal holds
    the artifact's first parts already (``journaled_parts``): then only the
    parts after them, added to it. ``None`` when nothing was added.
    """
    journaled = section.journaled_parts if section is not None else None
    event = TaskArtifactUpdateEvent()
    event.CopyFrom(envelope)
    event.artifact.CopyFrom(artifact)
    event.last_chunk = last_chunk
    if journaled is None or journaled > len(artifact.parts):
        event.append = False
        return event
    if journaled == len(artifact.parts):
        return None
    del event.artifact.parts[:journaled]
    event.append = True
    return event


def _as_int(version: TaskVersion) -> int:
    """The integer a version from this store wraps."""
    value = version._value  # noqa: SLF001 - a2a-sdk's own stores read it the same way
    if not isinstance(value, int):
        raise TypeError(f"PostgresVersionedTaskStore requires integer versions, got {type(value).__name__}")
    return value


class PostgresVersionedTaskStore(VersionedTaskStore):
    """``VersionedTaskStore`` for :class:`PostgresTaskStore`.

    The semantics are those of a2a-sdk's ``VersionedDatabaseTaskStore``, but
    for the sections of the SDK's streamed artifacts (see "Sections" below);
    the task tables differ too. The task itself stays in Aion's schema (``tasks``
    with ``task_messages`` and ``task_artifacts``), written by
    ``PostgresTaskStore.write``. The version and the journal are a2a-sdk's own
    tables and models, ``task_versions`` and ``task_events``, so a2a-sdk's
    ``DatabaseTaskEventStream``, and ``PostgresTaskEventStream`` over it,
    read what this store writes.

    * The version counts writes to the task: the first write sets 1, every
      later one adds 1. A write names the version it was derived from, and a
      stale one raises ``ConcurrentTaskModificationError``.
    * A write moving the task to ``CANCELED`` is not checked against a
      version: it overwrites a task that is not terminal, and is refused for
      one that is terminal or absent.
    * The event that produced the write is appended to ``task_events`` with
      the new version, in the same transaction - after the sections the
      write ends, see "Sections" below.
    * A write that journals an event also sends one
      ``pg_notify(<channel>, <task id>)`` in its transaction
      (``aion.server.tasks.event_stream.task_events_channel``): PostgreSQL
      delivers it once the transaction commits, and the subscriptions of the
      task on every server read the journal at once instead of at their next
      poll.
    * Every branch locks the version row before the task row, so concurrent
      writers cannot deadlock on the pair.

    Transient contention - a deadlock or a serialization failure - is retried
    a few times. A version conflict never is: it is the signal the caller
    reloads on.

    **Sections.** The chunks of the SDK's streamed artifacts
    (:data:`SECTION_ARTIFACT_IDS`: ``aion:stream-delta`` and
    ``aion:thinking-delta``) are written once per section, not once per
    chunk. This departs from a2a-sdk's contract, under which every ``save``
    persists the task and returns a new version:

    * A chunk of a task in an active state that does not end its section -
      ``lastChunk`` unset - is not written: ``save`` touches no table and
      returns the version it was given, which the task manager's next write
      names again. The store notes that the artifact has a section open.
    * The section is written by the task's next write: the chunk that ends it
      with ``lastChunk``, or any other write - a status, another artifact, a
      ``Task``, a write without an event. ``aion:thinking-delta`` never sets
      ``lastChunk``, so its section always ends this way. The task is written
      as given, and a2a-sdk's task manager gives every write the task it
      keeps in memory, with the chunks the store did not write applied to it
      (see ``docs/development/a2a-sdk-mapping.md``).
    * That write journals each open section as one event, then its own
      event - a ``Task`` before them, since a reader takes it for the whole
      task. A section of ``aion:stream-delta`` goes whole, starting the
      artifact over (``append`` unset); so does every written chunk of it,
      which is its section's event. A section of ``aion:thinking-delta``,
      which holds every thought of the task, adds the thoughts after the ones
      already journaled (``append`` set), unless it started the artifact
      over, follows a ``Task`` or follows a version conflict: then it goes
      whole. All of them are journaled at the write's version, in that order.
      A ``Task`` the agent hands over without an open section's artifact gets
      it from ``prev``, the task before the write, which the chunks were
      applied to.
    * A write that meets a version conflict leaves the sections open, and
      keeps each one's artifact from ``prev``. a2a-sdk then rereads the task
      and applies the event again (``EventConsumer._process_event``); that
      reread - a ``get`` from the same asyncio task as the write - gets the
      task with those artifacts laid over the stored ones, unless the stored
      task is terminal, so the event lands on the chunks it follows and the
      next write journals the sections.

    Clients and push receivers of the server running the task get every chunk
    as it comes: a2a-sdk hands an event to them whatever the store did with
    it. A server following the task from the journal gets each section once
    it ends, and a read gets the task as last written, without a section
    still open. Chunks that were not written are lost on a server that dies,
    and from a task that another server ends - a cancel, an abandoned task's
    settlement - which is written over the stored task. No write of a chunk
    meets that server's version, so the turn learns of the outcome from the
    journal (``ClusterTaskOutcomes``): as soon as that write's notification
    arrives, within the poll interval while the server's notifications do
    not, and at the listener's next catch-up, within about 10 s, when a
    server of an earlier version wrote it without one; a chunk already on its
    way can still reach a push receiver after the outcome that server pushed.
    """

    def __init__(
            self,
            store: PostgresTaskStore,
            *,
            max_attempts: int = _MAX_ATTEMPTS,
            retry_delay_s: float = _RETRY_DELAY_S,
    ) -> None:
        """Wrap ``store``, which keeps writing the task itself.

        Args:
            store: The store the task rows belong to.
            max_attempts: Attempts per call under transient contention.
            retry_delay_s: Base delay between those attempts.
        """
        self._store = store
        self._max_attempts = max_attempts
        self._retry_delay_s = retry_delay_s
        # Per task, the artifacts with a section open: chunks the task
        # manager applied to the task in memory and this store did not write.
        # Bounded by MAX_OPEN_SECTION_TASKS.
        self._open_sections: dict[str, dict[str, _OpenSection]] = {}
        # Per task whose write met a version conflict with sections open, the
        # asyncio task of that write: its next read of the task gets the
        # sections' carried artifacts.
        self._carried_for: dict[str, asyncio.Task | None] = {}

    @property
    def as_task_store(self) -> PostgresTaskStore:
        """The underlying unversioned store, for reads that need no version."""
        return self._store

    @property
    def owner_resolver(self):
        """The owner resolver of the underlying store."""
        return self._store.owner_resolver

    async def _retrying(self, operation):
        attempts = 0
        while True:
            attempts += 1
            try:
                return await operation()
            except DBAPIError as error:
                if not _is_transient(error) or attempts >= self._max_attempts:
                    raise
                await asyncio.sleep(self._retry_delay_s * attempts)

    async def save(
            self,
            task: Task,
            *,
            event: Event | None = None,
            prev: Task | None = None,
            prev_version: TaskVersion,
            context: ServerCallContext,
    ) -> TaskVersion:
        """Persist ``task`` with a compare-and-swap on its version.

        A chunk that leaves its section open is not written, and
        ``prev_version`` is returned as it is; any other write writes the
        task and journals its open sections. ``prev`` supplies an open
        section ``task`` does not carry, and after a version conflict the
        sections the writer's reread lays over the stored task. See the
        class docstring.

        Raises:
            ConcurrentTaskModificationError: If ``prev_version`` is stale, or
                a cancellation finds the task terminal or absent, or the task
                is new and its context is being deleted.
        """
        if self._leaves_section_open(task, event, prev_version):
            self._note_open_section(task.id, event, prev)
            return prev_version

        self._carried_for.pop(task.id, None)
        held = self._open_sections.pop(task.id, {})
        written = self._with_open_sections(task, prev, held)
        events = self._journaled_events(written, event, held)
        try:
            return await self._retrying(
                lambda: self._save_once(written, events=events, prev_version=prev_version, context=context)
            )
        except ConcurrentTaskModificationError:
            self._carry_over_conflict(task.id, event, prev, held)
            raise
        except BaseException:
            # Nothing was written, and the writer still holds the chunks:
            # its next write is the one that writes the sections.
            self._reopen_sections(task.id, held)
            raise

    @staticmethod
    def _leaves_section_open(task: Task, event: Event | None, prev_version: TaskVersion) -> bool:
        """Whether this write is a chunk that leaves its section open in a task that is active."""
        return (
            isinstance(event, TaskArtifactUpdateEvent)
            and event.artifact.artifact_id in SECTION_ARTIFACT_IDS
            and not event.last_chunk
            and not prev_version.is_missing
            and task.status.state in ACTIVE_TASK_STATES
        )

    def _note_open_section(self, task_id: str, chunk: TaskArtifactUpdateEvent, prev: Task | None) -> None:
        """Remember that ``chunk``'s artifact has a section open in ``task_id``.

        The journal holds the artifact as ``prev``, the task before the chunk,
        held it - unless the chunk starts the artifact over, or the artifact
        is ``aion:stream-delta``, whose section is always journaled whole.
        """
        sections = self._sections_of(task_id)
        artifact_id = chunk.artifact.artifact_id
        section = sections.get(artifact_id)
        if section is not None:
            if not chunk.append:
                section.journaled_parts = None
            return
        journaled = None
        if artifact_id != _ANSWER and chunk.append and prev is not None:
            journaled = next(
                (len(artifact.parts) for artifact in prev.artifacts if artifact.artifact_id == artifact_id), None
            )
        sections[artifact_id] = _OpenSection(_envelope(chunk), journaled)

    def _sections_of(self, task_id: str) -> dict[str, _OpenSection]:
        """The open sections of ``task_id``, a new entry forgetting the oldest at the bound."""
        sections = self._open_sections.get(task_id)
        if sections is None:
            if len(self._open_sections) >= MAX_OPEN_SECTION_TASKS:
                forgotten = next(iter(self._open_sections))
                del self._open_sections[forgotten]
                self._carried_for.pop(forgotten, None)
            sections = self._open_sections[task_id] = {}
        return sections

    def _reopen_sections(self, task_id: str, held: dict[str, _OpenSection]) -> None:
        """Put back the sections of a write that wrote nothing.

        Writes of one task take turns in its task manager, so no chunk of
        theirs was noted meanwhile.
        """
        if held:
            self._sections_of(task_id).update(held)

    def _carry_over_conflict(
            self,
            task_id: str,
            event: Event | None,
            prev: Task | None,
            held: dict[str, _OpenSection],
    ) -> None:
        """Keep the sections of a write that met a version conflict for the writer's reread.

        The chunks are in ``prev`` only: a2a-sdk drops the task it keeps and
        reads the stored one, which does not have them, and applies the event
        again - a chunk to an answer the stored task does not hold, a status
        after which the next chunk would. Each section keeps its artifact as
        ``prev`` holds it, before the event, and the reread from this asyncio
        task gets them (``get``); so does the artifact of a chunk that ends a
        section this store no longer had in mind. The other writer may have
        journaled a whole task meanwhile, so the next write journals each
        section whole.
        """
        sections = dict(held)
        if (
                isinstance(event, TaskArtifactUpdateEvent)
                and event.artifact.artifact_id in SECTION_ARTIFACT_IDS
                and event.artifact.artifact_id not in sections
        ):
            sections[event.artifact.artifact_id] = _OpenSection(_envelope(event), None)
        artifacts = {artifact.artifact_id: artifact for artifact in prev.artifacts} if prev is not None else {}
        carried = False
        for artifact_id, section in sections.items():
            section.journaled_parts = None
            artifact = artifacts.get(artifact_id)
            if artifact is None:
                section.carried = None
                continue
            section.carried = Artifact()
            section.carried.CopyFrom(artifact)
            carried = True
        if not carried:
            self._reopen_sections(task_id, held)
            return
        self._reopen_sections(task_id, sections)
        self._carried_for[task_id] = asyncio.current_task()

    def _with_carried_sections(self, task_id: str, stored: StoredTask | None) -> StoredTask | None:
        """``stored``, with the sections a conflicting write of this asyncio task carried over.

        Only the reread of the writer whose write met the conflict gets them,
        once: any other read gets the task as stored. A task that is gone or
        terminal takes none, and its sections are forgotten: nothing more is
        written to it.
        """
        claim = self._carried_for.get(task_id)
        if claim is None or claim is not asyncio.current_task():
            return stored
        del self._carried_for[task_id]
        if stored is None or stored.task.status.state in TERMINAL_TASK_STATES:
            self._open_sections.pop(task_id, None)
            return stored
        carried: dict[str, Artifact] = {}
        for artifact_id, section in self._open_sections.get(task_id, {}).items():
            if section.carried is not None:
                carried[artifact_id] = section.carried
                section.carried = None
        if not carried:
            return stored
        task = Task()
        task.CopyFrom(stored.task)
        for artifact in task.artifacts:
            if artifact.artifact_id in carried:
                artifact.CopyFrom(carried.pop(artifact.artifact_id))
        task.artifacts.extend(carried.values())
        return StoredTask(task, stored.version)

    @staticmethod
    def _with_open_sections(task: Task, prev: Task | None, held: dict[str, _OpenSection]) -> Task:
        """``task``, with the open sections it no longer holds taken from ``prev``.

        A ``Task`` the agent hands over replaces the task the task manager
        keeps, and may not carry an artifact whose section is open - the
        agent's thoughts, say. Its chunks were applied to the task before
        this write, ``prev``, and nowhere else. The store keeps an artifact a
        write leaves out as it is, so those chunks are written from ``prev``,
        and the task keeps them as it would have kept them chunk by chunk.
        """
        if not held or prev is None:
            return task
        holds = {artifact.artifact_id for artifact in task.artifacts}
        missing = [
            artifact
            for artifact in prev.artifacts
            if artifact.artifact_id in held and artifact.artifact_id not in holds
        ]
        if not missing:
            return task
        written = Task()
        written.CopyFrom(task)
        written.artifacts.extend(missing)
        return written

    @staticmethod
    def _journaled_events(
            task: Task,
            event: Event | None,
            held: dict[str, _OpenSection],
    ) -> list[Event]:
        """The events one write journals: its open sections, then its own event.

        Each section's event carries the artifact as ``task`` holds it (see
        ``_section_event``), in the envelope of the section's first unwritten
        chunk. An event of an artifact whose section is open, and every
        written chunk of ``aion:stream-delta``, is journaled as its section's
        event instead, in its own envelope and with its ``lastChunk``: its
        text is not journaled twice, and a follower never adds a section's
        end to the answer before it. The sections come before the event,
        which may end the task and with it a follower's subscription. A
        ``Task`` comes first instead: a follower takes it for the whole task,
        and the sections it does not carry follow it whole.
        """
        artifacts = {artifact.artifact_id: artifact for artifact in task.artifacts}
        own = (
            event.artifact.artifact_id
            if isinstance(event, TaskArtifactUpdateEvent)
            and (event.artifact.artifact_id in held or event.artifact.artifact_id == _ANSWER)
            and event.artifact.artifact_id in artifacts
            else None
        )
        if isinstance(event, Task):
            carried = {artifact.artifact_id for artifact in event.artifacts}
            return [
                event,
                *(
                    _section_event(section.envelope, artifacts[artifact_id], None, last_chunk=False)
                    for artifact_id, section in held.items()
                    if artifact_id in artifacts and artifact_id not in carried
                ),
            ]
        events: list[Event] = [
            journaled
            for artifact_id, section in held.items()
            if artifact_id in artifacts and artifact_id != own
            for journaled in (_section_event(section.envelope, artifacts[artifact_id], section, last_chunk=False),)
            if journaled is not None
        ]
        if own is not None:
            journaled = _section_event(event, artifacts[own], held.get(own), last_chunk=event.last_chunk)
            events.append(journaled if journaled is not None else event)
        elif event is not None:
            events.append(event)
        return events

    async def _save_once(
            self,
            task: Task,
            *,
            events: Sequence[Event],
            prev_version: TaskVersion,
            context: ServerCallContext | None,
    ) -> TaskVersion:
        task_uuid = uuid.UUID(task.id)
        write_owner = self._store._write_owner(context)  # noqa: SLF001
        async with db_manager.get_session() as session:
            async with session.begin():
                if task.status.state == a2a_pb2.TaskState.TASK_STATE_CANCELED:
                    stored = await self._lock_version(session, task.id)
                    current = await TasksRepository(session).find_by_id_for_update(
                        task_uuid, self._store.agent_id, owner_scope=write_owner
                    )
                    if current is None or current.status.state in TERMINAL_TASK_STATES:
                        raise ConcurrentTaskModificationError(task.id)
                    new_version = (stored or 0) + 1
                    if stored is None:
                        await self._insert_version(session, task.id, write_owner, new_version)
                    else:
                        await self._set_version(session, task.id, new_version)
                elif prev_version.is_missing:
                    new_version = 1
                    await self._insert_version(session, task.id, write_owner, new_version)
                else:
                    new_version = _as_int(prev_version) + 1
                    result = await session.execute(
                        update(TaskVersionModel)
                        .where(
                            TaskVersionModel.task_id == task.id,
                            TaskVersionModel.version == _as_int(prev_version),
                        )
                        .values(version=new_version)
                    )
                    if result.rowcount == 0:
                        raise ConcurrentTaskModificationError(task.id)

                owner = await self._store.write(session, task, context)
                if write_owner is None:
                    # A context-less write keeps the recorded owner, which is
                    # only known once the task row has been read.
                    await session.execute(
                        update(TaskVersionModel)
                        .where(TaskVersionModel.task_id == task.id)
                        .values(owner=owner)
                    )

                # One statement per event, so their journal order is the
                # order of the list.
                for event in events:
                    await session.execute(
                        insert(TaskEventModel).values(
                            task_id=task.id,
                            owner=owner,
                            task_version=new_version,
                            event_data=to_stream_response(self._persistable_event(event)).SerializeToString(),
                        )
                    )
                if events:
                    # Wakes the task's subscriptions on every server once
                    # this transaction commits, and never if it rolls back.
                    await session.execute(select(func.pg_notify(task_events_channel(), task.id)))
        return TaskVersion(new_version)

    def _persistable_event(self, event: Event) -> Event:
        """The event as it may be journaled: guarded like the task it produced.

        The journal is persistence too, read back by every replica that
        follows the task, so inline file content the store strips from a task
        is stripped from the event that carries it as well.
        """
        if not self._store.guards_inline_files:
            return event
        if isinstance(event, Task):
            return strip_inline_file_content(event)
        if isinstance(event, TaskStatusUpdateEvent) and event.status.HasField("message"):
            probe = Task(id=event.task_id, status=event.status)
            guarded = strip_inline_file_content(probe)
            if guarded is probe:
                return event
            copy = TaskStatusUpdateEvent()
            copy.CopyFrom(event)
            copy.status.CopyFrom(guarded.status)
            return copy
        if isinstance(event, TaskArtifactUpdateEvent):
            probe = Task(id=event.task_id, artifacts=[event.artifact])
            guarded = strip_inline_file_content(probe)
            if guarded is probe:
                return event
            copy = TaskArtifactUpdateEvent()
            copy.CopyFrom(event)
            copy.artifact.CopyFrom(guarded.artifacts[0])
            return copy
        return event

    @staticmethod
    async def _lock_version(session: AsyncSession, task_id: str) -> int | None:
        return (
            await session.execute(
                select(TaskVersionModel.version)
                .where(TaskVersionModel.task_id == task_id)
                .with_for_update()
            )
        ).scalar_one_or_none()

    @staticmethod
    async def _insert_version(
            session: AsyncSession, task_id: str, owner: str | None, version: int
    ) -> None:
        # The insert is what makes one of two concurrent first writers lose.
        try:
            async with session.begin_nested():
                await session.execute(
                    insert(TaskVersionModel).values(task_id=task_id, owner=owner, version=version)
                )
        except IntegrityError as error:
            raise ConcurrentTaskModificationError(task_id) from error

    @staticmethod
    async def _set_version(session: AsyncSession, task_id: str, version: int) -> None:
        await session.execute(
            update(TaskVersionModel)
            .where(TaskVersionModel.task_id == task_id)
            .values(version=version)
        )

    async def get(
            self, task_id: str, context: ServerCallContext | None
    ) -> StoredTask | None:
        """The task with the version it was read at, or ``None`` if absent.

        The task and its version come from one ``REPEATABLE READ`` snapshot. A
        task written before versions existed has no version row and reads as
        ``TaskVersion.MISSING``.
        """
        try:
            task_uuid = uuid.UUID(task_id)
        except ValueError:
            return None
        stored = await self._retrying(lambda: self._get_once(task_uuid, task_id, context))
        return self._with_carried_sections(task_id, stored)

    async def _get_once(
            self, task_uuid: uuid.UUID, task_id: str, context: ServerCallContext | None
    ) -> StoredTask | None:
        async with db_manager.get_session() as session:
            async with session.begin():
                await self._store._repeatable_read(session)  # noqa: SLF001
                task = await self._store.get_in_session(session, task_uuid, context)
                if task is None:
                    return None
                version = (
                    await session.execute(
                        select(TaskVersionModel.version).where(TaskVersionModel.task_id == task_id)
                    )
                ).scalar_one_or_none()
        return StoredTask(task, TaskVersion(version) if version is not None else TaskVersion.MISSING)

    async def list(
            self,
            params: a2a_pb2.ListTasksRequest,
            context: ServerCallContext,
    ) -> a2a_pb2.ListTasksResponse:
        """List tasks through the underlying store."""
        return await self._store.list(params, context)

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        """Delete a task with its version row and journal through the underlying store.

        The task's open sections are forgotten: there is no task left to
        write them into.
        """
        await self._store.delete(task_id, context)
        self._open_sections.pop(task_id, None)
        self._carried_for.pop(task_id, None)
