"""``PostgresVersionedTaskStore`` writes the SDK's streamed artifacts once per section.

A chunk of ``aion:stream-delta`` or ``aion:thinking-delta`` that leaves its
section open is not written: ``save`` returns the version it was given. The
task's next write - the chunk that ends the section, or any other write -
writes the task a2a-sdk's task manager holds in memory, with every chunk
applied, and journals each open section before its own event: the answer
whole, starting the artifact over, the thoughts from where the journal left
them. A write another server overtook leaves the sections to the writer's
reread of the task, which a2a-sdk applies the event to again.

The first group drives the store directly, the way a2a-sdk's task manager
calls it. The last tests run a real a2a-sdk ``ActiveTask`` over the store:
they fail if a2a-sdk stops handing ``save`` the task it keeps in memory, the
task the skipped chunks live in until their section is written, or stops
rereading the task from the store after a version conflict.
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from a2a.auth.user import User
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.cluster import ConcurrentTaskModificationError, DatabaseTaskEventStream, TaskVersion
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.tasks.task_manager import append_artifact_to_task
from a2a.types import (
    Artifact,
    Part,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from sqlalchemy import text

from .postgres_support import POSTGRES_TEST_URL, prepared_database, stores, task_version, truncate
from .postgres_support import db_manager as _db_manager

from aion.core.a2a.deltas import stream_delta_chunk, stream_delta_end, thinking_delta  # noqa: E402
from aion.core.a2a.enums import ArtifactId  # noqa: E402
from aion.server.tasks.stores import postgres_versioned_task_store  # noqa: E402

pytestmark = [
    pytest.mark.skipif(not POSTGRES_TEST_URL, reason="POSTGRES_TEST_URL is not set"),
    pytest.mark.asyncio(loop_scope="module"),
]

AGENT = "sections-agent"
STREAM = ArtifactId.STREAM_DELTA.value
THINKING = ArtifactId.THINKING_DELTA.value


class _User(User):
    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return "alice"


ALICE = ServerCallContext(user=_User())


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def _database():
    async with prepared_database() as manager:
        yield manager


@pytest_asyncio.fixture(loop_scope="module")
async def versioned(_database):
    await truncate()
    _, store = stores(AGENT)
    return store


class _Writer:
    """Writes one task the way a2a-sdk's task manager does: events applied in memory, the whole task saved."""

    def __init__(self, store, state: TaskState = TaskState.TASK_STATE_WORKING) -> None:
        self.store = store
        self.task = Task(id=str(uuid.uuid4()), context_id="ctx", status=TaskStatus(state=state))
        self.version = TaskVersion.MISSING

    async def start(self) -> "_Writer":
        self.version = await self.store.save(
            self.task, event=self.task, prev=None, prev_version=self.version, context=ALICE
        )
        return self

    async def apply(self, event) -> TaskVersion:
        task = Task()
        task.CopyFrom(self.task)
        if isinstance(event, TaskArtifactUpdateEvent):
            append_artifact_to_task(task, event)
        elif isinstance(event, TaskStatusUpdateEvent):
            task.status.CopyFrom(event.status)
        self.version = await self.store.save(
            task, event=event, prev=self.task, prev_version=self.version, context=ALICE
        )
        self.task = task
        return self.version

    def chunk(self, text: str, *, append: bool = True, last: bool = False) -> TaskArtifactUpdateEvent:
        return stream_delta_chunk(
            task_id=self.task.id, context_id="ctx", parts=[Part(text=text)], append=append, last_chunk=last
        )

    def end(self) -> TaskArtifactUpdateEvent:
        return stream_delta_end(task_id=self.task.id, context_id="ctx")

    def thought(self, text: str, *, first: bool) -> TaskArtifactUpdateEvent:
        event = thinking_delta(task_id=self.task.id, context_id="ctx", text=text)
        event.append = not first
        return event

    def status(self, state: TaskState) -> TaskStatusUpdateEvent:
        return TaskStatusUpdateEvent(task_id=self.task.id, context_id="ctx", status=TaskStatus(state=state))


async def _journal(task_id: str) -> list[tuple[int, object]]:
    """``(task_version, event)`` of every journal entry of a task, in order."""
    from a2a.server.cluster.database_event_stream import stream_response_to_event
    from a2a.types.a2a_pb2 import StreamResponse

    async with _db_manager.get_session() as session:
        rows = (
            await session.execute(
                text("SELECT task_version, event_data FROM task_events WHERE task_id = :id ORDER BY seq"),
                {"id": task_id},
            )
        ).all()
    entries = []
    for version, data in rows:
        response = StreamResponse()
        response.ParseFromString(data)
        entries.append((version, stream_response_to_event(response)))
    return entries


async def _stored(store, task_id: str) -> Task:
    return (await store.get(task_id, ALICE)).task


def _texts(artifact: Artifact) -> str:
    return "".join(part.text for part in artifact.parts)


def _artifact(task: Task, artifact_id: str) -> Artifact | None:
    return next((artifact for artifact in task.artifacts if artifact.artifact_id == artifact_id), None)


def _applied(task: Task, event) -> Task:
    """``task`` after ``event``, as a client following the task builds it."""
    if isinstance(event, Task):
        return event
    followed = Task()
    followed.CopyFrom(task)
    if isinstance(event, TaskArtifactUpdateEvent):
        append_artifact_to_task(followed, event)
    elif isinstance(event, TaskStatusUpdateEvent):
        followed.status.CopyFrom(event.status)
    return followed


def _replayed(entries) -> Task:
    """The task a reader of the whole journal builds."""
    task = Task()
    for _, event in entries:
        task = _applied(task, event)
    return task


async def _overtake(task_id: str, state: TaskState = TaskState.TASK_STATE_WORKING) -> None:
    """Another server's store writes the task: as stored, in ``state``."""
    _, other = stores(AGENT)
    stored = await other.get(task_id, ALICE)
    task = Task()
    task.CopyFrom(stored.task)
    task.status.CopyFrom(TaskStatus(state=state))
    await other.save(task, event=task, prev=stored.task, prev_version=stored.version, context=ALICE)


async def _reread(store, writer: "_Writer") -> None:
    """What a2a-sdk does after a version conflict: read the task again."""
    stored = await store.get(writer.task.id, ALICE)
    writer.task, writer.version = stored.task, stored.version


async def test_a_chunk_that_leaves_its_section_open_is_not_written(versioned) -> None:
    writer = await _Writer(versioned).start()

    for index, text_ in enumerate(("one ", "two ")):
        assert await writer.apply(writer.chunk(text_, append=index > 0)) == TaskVersion(1)

    assert await task_version(writer.task.id) == 1
    assert len(await _journal(writer.task.id)) == 1
    assert _artifact(await _stored(versioned, writer.task.id), STREAM) is None


async def test_the_chunk_that_ends_a_section_writes_it_whole_in_one_journal_entry(versioned) -> None:
    writer = await _Writer(versioned).start()
    for index, text_ in enumerate(("one ", "two ", "three")):
        await writer.apply(writer.chunk(text_, append=index > 0))

    version = await writer.apply(writer.chunk("!", last=True))

    assert version == TaskVersion(2)
    assert _texts(_artifact(await _stored(versioned, writer.task.id), STREAM)) == "one two three!"
    entries = await _journal(writer.task.id)
    assert [entry_version for entry_version, _ in entries] == [1, 2]
    section = entries[1][1]
    assert isinstance(section, TaskArtifactUpdateEvent)
    assert (section.append, section.last_chunk) == (False, True)
    assert _texts(section.artifact) == "one two three!"
    assert section.metadata == writer.chunk("x").metadata, "the section lost the chunks' schema marker"


async def test_the_end_mark_ends_the_section_like_a_last_chunk(versioned) -> None:
    writer = await _Writer(versioned).start()
    await writer.apply(writer.chunk("whole", append=False))

    await writer.apply(writer.end())

    entries = await _journal(writer.task.id)
    assert [entry_version for entry_version, _ in entries] == [1, 2]
    assert _texts(entries[1][1].artifact) == "whole"
    assert entries[1][1].last_chunk


async def test_a_section_in_one_chunk_is_written_at_once(versioned) -> None:
    """An agent that does not stream sends each section as one chunk with ``lastChunk``."""
    writer = await _Writer(versioned).start()

    version = await writer.apply(writer.chunk("all of it", append=False, last=True))

    assert version == TaskVersion(2)
    entries = await _journal(writer.task.id)
    assert (entries[1][1].append, _texts(entries[1][1].artifact)) == (False, "all of it")


async def test_a_status_ends_the_open_sections_and_journals_them_before_itself(versioned) -> None:
    """Thoughts never set ``lastChunk``; the next write ends them."""
    writer = await _Writer(versioned).start()
    await writer.apply(writer.thought("hmm", first=True))
    await writer.apply(writer.chunk("answer ", append=False))
    await writer.apply(writer.thought(" aha", first=False))
    await writer.apply(writer.chunk("so far"))

    version = await writer.apply(writer.status(TaskState.TASK_STATE_WORKING))

    assert version == TaskVersion(2)
    stored = await _stored(versioned, writer.task.id)
    assert _texts(_artifact(stored, THINKING)) == "hmm aha"
    assert _texts(_artifact(stored, STREAM)) == "answer so far"
    entries = await _journal(writer.task.id)
    assert [entry_version for entry_version, _ in entries] == [1, 2, 2, 2]
    thinking, stream, status = (event for _, event in entries[1:])
    assert (thinking.artifact.artifact_id, thinking.append, _texts(thinking.artifact)) == (THINKING, False, "hmm aha")
    assert (stream.artifact.artifact_id, stream.append, stream.last_chunk) == (STREAM, False, False)
    assert _texts(stream.artifact) == "answer so far"
    assert isinstance(status, TaskStatusUpdateEvent)


async def test_a_section_the_status_ended_goes_on_from_what_was_written(versioned) -> None:
    """A chunk after the write continues the artifact; the next write journals it whole again."""
    writer = await _Writer(versioned).start()
    await writer.apply(writer.chunk("first ", append=False))
    await writer.apply(writer.status(TaskState.TASK_STATE_WORKING))

    await writer.apply(writer.chunk("second"))
    await writer.apply(writer.end())

    entries = await _journal(writer.task.id)
    assert _texts(entries[-1][1].artifact) == "first second"
    assert entries[-1][1].append is False


async def test_the_next_section_starts_the_artifact_over(versioned) -> None:
    writer = await _Writer(versioned).start()
    await writer.apply(writer.chunk("old", append=False))
    await writer.apply(writer.end())

    await writer.apply(writer.chunk("new", append=False))
    await writer.apply(writer.chunk(" one"))
    await writer.apply(writer.end())

    assert _texts(_artifact(await _stored(versioned, writer.task.id), STREAM)) == "new one"
    entries = await _journal(writer.task.id)
    assert [(version, _texts(event.artifact)) for version, event in entries[1:]] == [(2, "old"), (3, "new one")]


async def test_a_write_without_an_event_writes_the_sections_and_journals_only_them(versioned) -> None:
    writer = await _Writer(versioned).start()
    await writer.apply(writer.chunk("kept", append=False))

    version = await versioned.save(writer.task, event=None, prev=None, prev_version=writer.version, context=ALICE)

    assert version == TaskVersion(2)
    entries = await _journal(writer.task.id)
    assert [(entry_version, _texts(event.artifact)) for entry_version, event in entries[1:]] == [(2, "kept")]


async def test_a_task_handed_over_without_the_open_thoughts_keeps_them(versioned) -> None:
    """A ``Task`` replaces the task the manager keeps; the thoughts come from the task before it."""
    writer = await _Writer(versioned).start()
    await writer.apply(writer.thought("first", first=True))
    await writer.apply(writer.thought(" second", first=False))
    handed_over = Task(id=writer.task.id, context_id="ctx", status=TaskStatus(state=TaskState.TASK_STATE_WORKING))

    version = await versioned.save(
        handed_over, event=handed_over, prev=writer.task, prev_version=writer.version, context=ALICE
    )

    assert version == TaskVersion(2)
    assert not handed_over.artifacts, "the task the manager keeps was changed"
    assert _texts(_artifact(await _stored(versioned, writer.task.id), THINKING)) == "first second"
    entries = await _journal(writer.task.id)
    assert [type(event).__name__ for _, event in entries[1:]] == ["Task", "TaskArtifactUpdateEvent"]
    assert _texts(entries[2][1].artifact) == "first second"


async def test_a_task_handed_over_with_the_open_section_is_its_only_journal_entry(versioned) -> None:
    writer = await _Writer(versioned).start()
    await writer.apply(writer.chunk("carried", append=False))
    handed_over = Task()
    handed_over.CopyFrom(writer.task)

    await versioned.save(handed_over, event=handed_over, prev=writer.task, prev_version=writer.version, context=ALICE)

    assert _texts(_artifact(await _stored(versioned, writer.task.id), STREAM)) == "carried"
    entries = await _journal(writer.task.id)
    assert [type(event).__name__ for _, event in entries[1:]] == ["Task"]


async def test_a_follower_on_another_server_gets_the_section_whole_when_it_ends(versioned) -> None:
    """a2a-sdk's own event stream, reading after the version the follower's snapshot had."""
    writer = await _Writer(versioned).start()
    stream = DatabaseTaskEventStream(_db_manager.get_engine(), create_table=False, poll_interval_s=0.01)
    snapshot = await versioned.get(writer.task.id, ALICE)

    for index in range(5):
        await writer.apply(writer.chunk(f"[{index}]", append=index > 0))
    await writer.apply(writer.end())
    await writer.apply(writer.status(TaskState.TASK_STATE_COMPLETED))

    followed = []
    async for versioned_event in stream.subscribe(writer.task.id, after=snapshot.version):
        followed.append(versioned_event.event)
        if isinstance(versioned_event.event, TaskStatusUpdateEvent):
            break
    section, outcome = followed
    assert (section.append, section.last_chunk, _texts(section.artifact)) == (False, True, "[0][1][2][3][4]")
    assert outcome.status.state == TaskState.TASK_STATE_COMPLETED


async def test_an_overtaken_chunk_lands_on_the_section_the_writer_rereads(versioned) -> None:
    """Nothing of the answer is stored yet: the reread carries the chunks before the overtaken one."""
    writer = await _Writer(versioned).start()
    await writer.apply(writer.chunk("one ", append=False))
    await writer.apply(writer.chunk("two "))
    await _overtake(writer.task.id)

    with pytest.raises(ConcurrentTaskModificationError):
        await writer.apply(writer.chunk("three", last=True))
    await _reread(versioned, writer)

    assert writer.version == TaskVersion(2)
    assert _texts(_artifact(writer.task, STREAM)) == "one two "
    await writer.apply(writer.chunk("three", last=True))
    assert _texts(_artifact(await _stored(versioned, writer.task.id), STREAM)) == "one two three"
    entries = await _journal(writer.task.id)
    section = entries[-1][1]
    assert (entries[-1][0], section.append, section.last_chunk) == (3, False, True)
    assert _texts(_artifact(_replayed(entries), STREAM)) == "one two three"


async def test_an_overtaken_section_does_not_land_on_the_answer_before_it(versioned) -> None:
    writer = await _Writer(versioned).start()
    await writer.apply(writer.chunk("old", append=False, last=True))
    await writer.apply(writer.chunk("new ", append=False))
    await _overtake(writer.task.id)

    with pytest.raises(ConcurrentTaskModificationError):
        await writer.apply(writer.chunk("one", last=True))
    await _reread(versioned, writer)
    await writer.apply(writer.chunk("one", last=True))

    assert _texts(_artifact(await _stored(versioned, writer.task.id), STREAM)) == "new one"
    assert _texts(_artifact(_replayed(await _journal(writer.task.id)), STREAM)) == "new one"


async def test_an_overtaken_status_leaves_the_section_open_for_the_chunks_after_it(versioned) -> None:
    writer = await _Writer(versioned).start()
    await writer.apply(writer.thought("hmm", first=True))
    await writer.apply(writer.status(TaskState.TASK_STATE_WORKING))
    await writer.apply(writer.thought(" so", first=False))
    await writer.apply(writer.chunk("one ", append=False))
    await _overtake(writer.task.id)

    with pytest.raises(ConcurrentTaskModificationError):
        await writer.apply(writer.status(TaskState.TASK_STATE_WORKING))
    await _reread(versioned, writer)
    await writer.apply(writer.status(TaskState.TASK_STATE_WORKING))
    await writer.apply(writer.chunk("two"))
    await writer.apply(writer.end())

    stored = await _stored(versioned, writer.task.id)
    assert (_texts(_artifact(stored, STREAM)), _texts(_artifact(stored, THINKING))) == ("one two", "hmm so")
    entries = await _journal(writer.task.id)
    # The other server journaled a whole task meanwhile: the thoughts go whole again.
    thoughts = [event for _, event in entries if isinstance(event, TaskArtifactUpdateEvent)
                and event.artifact.artifact_id == THINKING]
    assert [(event.append, _texts(event.artifact)) for event in thoughts] == [(False, "hmm"), (False, "hmm so")]
    replayed = _replayed(entries)
    assert (_texts(_artifact(replayed, STREAM)), _texts(_artifact(replayed, THINKING))) == ("one two", "hmm so")


async def test_only_the_overtaken_writer_rereads_its_open_sections_and_only_once(versioned) -> None:
    """``GetTask`` and every other reader get the task as stored, without a section still open."""
    writer = await _Writer(versioned).start()
    await writer.apply(writer.chunk("open", append=False))
    await _overtake(writer.task.id)
    with pytest.raises(ConcurrentTaskModificationError):
        await writer.apply(writer.status(TaskState.TASK_STATE_WORKING))

    elsewhere = await asyncio.create_task(versioned.get(writer.task.id, ALICE))
    reread = await versioned.get(writer.task.id, ALICE)
    again = await versioned.get(writer.task.id, ALICE)

    assert _artifact(elsewhere.task, STREAM) is None
    assert _texts(_artifact(reread.task, STREAM)) == "open"
    assert _artifact(again.task, STREAM) is None


async def test_an_overtaken_writer_rereads_a_task_ended_elsewhere_as_stored(versioned) -> None:
    """Nothing more is written to a terminal task: its sections are forgotten."""
    writer = await _Writer(versioned).start()
    await writer.apply(writer.chunk("open", append=False))
    await _overtake(writer.task.id, TaskState.TASK_STATE_CANCELED)
    with pytest.raises(ConcurrentTaskModificationError):
        await writer.apply(writer.chunk(" end", last=True))

    reread = await versioned.get(writer.task.id, ALICE)

    assert reread.task.status.state == TaskState.TASK_STATE_CANCELED
    assert _artifact(reread.task, STREAM) is None
    assert writer.task.id not in versioned._open_sections


async def test_a_failed_write_leaves_the_sections_to_the_next_one(versioned, monkeypatch) -> None:
    """The writer still holds the chunks; its next write, the FAILED a2a-sdk records, journals them."""
    writer = await _Writer(versioned).start()
    await writer.apply(writer.chunk("kept", append=False))
    write = versioned.as_task_store.write
    monkeypatch.setattr(versioned.as_task_store, "write", AsyncMock(side_effect=RuntimeError("down")))

    with pytest.raises(RuntimeError):
        await writer.apply(writer.status(TaskState.TASK_STATE_WORKING))

    monkeypatch.setattr(versioned.as_task_store, "write", write)
    await writer.apply(writer.status(TaskState.TASK_STATE_FAILED))
    entries = await _journal(writer.task.id)
    assert [(version, type(event).__name__) for version, event in entries[1:]] == [
        (2, "TaskArtifactUpdateEvent"),
        (2, "TaskStatusUpdateEvent"),
    ]
    assert _texts(entries[1][1].artifact) == "kept"


async def test_a_chunk_of_a_task_waiting_for_input_is_written_as_it_comes(versioned) -> None:
    writer = await _Writer(versioned, TaskState.TASK_STATE_INPUT_REQUIRED).start()

    assert await writer.apply(writer.chunk("written", append=False)) == TaskVersion(2)


async def test_a_first_write_is_written_whatever_its_event(versioned) -> None:
    writer = _Writer(versioned)

    version = await versioned.save(
        writer.task, event=writer.chunk("first", append=False), prev=None,
        prev_version=TaskVersion.MISSING, context=ALICE,
    )

    assert version == TaskVersion(1)


async def test_other_artifacts_are_written_chunk_by_chunk(versioned) -> None:
    writer = await _Writer(versioned).start()
    event = TaskArtifactUpdateEvent(
        task_id=writer.task.id, context_id="ctx", artifact=Artifact(artifact_id="report", parts=[Part(text="x")])
    )

    assert await writer.apply(event) == TaskVersion(2)


async def test_thoughts_journal_only_what_came_after_the_last_write(versioned) -> None:
    """The thoughts artifact holds every thought of the task; each write adds the new ones."""
    writer = await _Writer(versioned).start()
    await writer.apply(writer.thought("a", first=True))
    await writer.apply(writer.thought(" b", first=False))
    await writer.apply(writer.status(TaskState.TASK_STATE_WORKING))
    await writer.apply(writer.thought(" c", first=False))
    await writer.apply(writer.thought(" d", first=False))

    await writer.apply(writer.status(TaskState.TASK_STATE_WORKING))

    entries = await _journal(writer.task.id)
    thoughts = [(version, event.append, _texts(event.artifact)) for version, event in entries
                if isinstance(event, TaskArtifactUpdateEvent)]
    assert thoughts == [(2, False, "a b"), (3, True, " c d")]
    assert _texts(_artifact(_replayed(entries), THINKING)) == "a b c d"
    assert _texts(_artifact(await _stored(versioned, writer.task.id), THINKING)) == "a b c d"


async def test_thoughts_that_start_over_are_journaled_whole(versioned) -> None:
    writer = await _Writer(versioned).start()
    await writer.apply(writer.thought("old", first=True))
    await writer.apply(writer.status(TaskState.TASK_STATE_WORKING))
    await writer.apply(writer.thought(" more", first=False))
    await writer.apply(writer.thought("new", first=True))

    await writer.apply(writer.status(TaskState.TASK_STATE_WORKING))

    last = [event for _, event in await _journal(writer.task.id) if isinstance(event, TaskArtifactUpdateEvent)][-1]
    assert (last.append, _texts(last.artifact)) == (False, "new")


async def test_a_closing_chunk_of_a_section_no_longer_in_mind_is_journaled_whole(versioned, monkeypatch) -> None:
    """The bound forgot the section; the chunk that ends it still journals the answer whole."""
    monkeypatch.setattr(postgres_versioned_task_store, "MAX_OPEN_SECTION_TASKS", 1)
    writer, other = await _Writer(versioned).start(), await _Writer(versioned).start()
    await writer.apply(writer.chunk("one ", append=False))
    await writer.apply(writer.chunk("two "))
    await other.apply(other.chunk("elsewhere", append=False))
    assert writer.task.id not in versioned._open_sections

    await writer.apply(writer.chunk("three", last=True))

    section = (await _journal(writer.task.id))[-1][1]
    assert (section.append, section.last_chunk, _texts(section.artifact)) == (False, True, "one two three")


async def test_delete_forgets_the_tasks_open_sections(versioned) -> None:
    writer = await _Writer(versioned).start()
    await writer.apply(writer.chunk("gone", append=False))

    await versioned.delete(writer.task.id, ALICE)

    assert writer.task.id not in versioned._open_sections


async def test_the_open_sections_of_a_bounded_number_of_tasks_are_kept(versioned, monkeypatch) -> None:
    monkeypatch.setattr(postgres_versioned_task_store, "MAX_OPEN_SECTION_TASKS", 2)
    writers = [await _Writer(versioned).start() for _ in range(3)]

    for writer in writers:
        await writer.apply(writer.chunk("open", append=False))

    assert list(versioned._open_sections) == [writers[1].task.id, writers[2].task.id]


# A real ActiveTask over the store.


class _ScriptedExecutor(AgentExecutor):
    def __init__(self, events) -> None:
        self._events = events

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        for event in self._events:
            await event_queue.enqueue_event(event)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        pass


@pytest.fixture
def execution_scope():
    from aion.server.agent.execution.scope import clear_execution_scope, init_execution_scope

    init_execution_scope()
    yield
    clear_execution_scope()


async def test_an_active_task_streams_every_chunk_and_writes_the_section_once(versioned, execution_scope) -> None:
    """Every chunk reaches the subscriber and the push sender; the store gets the section whole."""
    from aion.server.agent.execution import AionActiveTaskRegistry

    task_id, context_id, count = str(uuid.uuid4()), "ctx", 20
    chunks = [
        stream_delta_chunk(
            task_id=task_id, context_id=context_id, parts=[Part(text=f"[{index}]")], append=index > 0
        )
        for index in range(count)
    ]
    events = [
        Task(id=task_id, context_id=context_id, status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED)),
        TaskStatusUpdateEvent(
            task_id=task_id, context_id=context_id, status=TaskStatus(state=TaskState.TASK_STATE_WORKING)
        ),
        *chunks,
        stream_delta_end(task_id=task_id, context_id=context_id),
        TaskStatusUpdateEvent(
            task_id=task_id, context_id=context_id, status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED)
        ),
    ]
    push = Mock()
    push.send_notification = AsyncMock()
    registry = AionActiveTaskRegistry(agent_executor=_ScriptedExecutor(events), task_store=versioned, push_sender=push)
    active = await registry.get_or_create(
        task_id, call_context=ALICE, context_id=context_id, create_task_if_missing=True
    )

    received = [
        event
        async for event in active.subscribe(
            request=RequestContext(call_context=ALICE, task_id=task_id, context_id=context_id)
        )
    ]
    for _ in range(500):
        pushed = [call.args[1] for call in push.send_notification.await_args_list]
        if any(isinstance(event, (Task, TaskStatusUpdateEvent)) and event.status.state
               == TaskState.TASK_STATE_COMPLETED for event in pushed):
            break
        await asyncio.sleep(0.01)
    await registry.aclose()

    expected = "".join(f"[{index}]" for index in range(count))
    streamed = [event for event in received if isinstance(event, TaskArtifactUpdateEvent)]
    assert len(streamed) == count + 1, "a chunk did not reach the subscriber"
    assert len([event for event in pushed if isinstance(event, TaskArtifactUpdateEvent)]) == count + 1, (
        "a chunk was not pushed"
    )
    stored = await _stored(versioned, task_id)
    assert stored.status.state == TaskState.TASK_STATE_COMPLETED
    assert [part.text for part in _artifact(stored, STREAM).parts] == [expected]
    entries = await _journal(task_id)
    sections = [event for _, event in entries if isinstance(event, TaskArtifactUpdateEvent)]
    assert len(sections) == 1 and _texts(sections[0].artifact) == expected, entries
    assert (sections[0].append, sections[0].last_chunk) == (False, True)
    # The task, WORKING, the section and COMPLETED: four writes, whatever the chunk count.
    assert await task_version(task_id) == 4
    assert len(entries) == 4


class _GatedExecutor(AgentExecutor):
    """Enqueues ``before``, waits for ``gate``, then enqueues ``after``."""

    def __init__(self, before, gate: asyncio.Event, after) -> None:
        self._before, self._gate, self._after = before, gate, after

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        for event in self._before:
            await event_queue.enqueue_event(event)
        await self._gate.wait()
        for event in self._after:
            await event_queue.enqueue_event(event)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        pass


def _start(task_id: str) -> list:
    return [
        Task(id=task_id, context_id="ctx", status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED)),
        TaskStatusUpdateEvent(task_id=task_id, context_id="ctx", status=TaskStatus(state=TaskState.TASK_STATE_WORKING)),
    ]


def _completed(task_id: str) -> TaskStatusUpdateEvent:
    return TaskStatusUpdateEvent(
        task_id=task_id, context_id="ctx", status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED)
    )


def _answer(task_id: str, text_: str, *, append: bool = True, last: bool = False) -> TaskArtifactUpdateEvent:
    return stream_delta_chunk(
        task_id=task_id, context_id="ctx", parts=[Part(text=text_)], append=append, last_chunk=last
    )


def _thought(task_id: str, text_: str, *, first: bool) -> TaskArtifactUpdateEvent:
    event = thinking_delta(task_id=task_id, context_id="ctx", text=text_)
    event.append = not first
    return event


async def _overtaken_turn(store, task_id: str, before: list, after: list) -> tuple[list, Task]:
    """Run a turn whose task another server writes once ``before`` reached the subscriber.

    Returns what the subscriber received and the task a server following the
    journal - a2a-sdk's ``DatabaseTaskEventStream`` - builds up to the outcome.
    """
    from aion.server.agent.execution import AionActiveTaskRegistry

    gate, at_gate = asyncio.Event(), asyncio.Event()
    marker = before[-1]
    push = Mock()
    push.send_notification = AsyncMock()
    registry = AionActiveTaskRegistry(
        agent_executor=_GatedExecutor(before, gate, after), task_store=store, push_sender=push
    )
    active = await registry.get_or_create(task_id, call_context=ALICE, context_id="ctx", create_task_if_missing=True)
    received = []

    async def subscribe() -> None:
        request = RequestContext(call_context=ALICE, task_id=task_id, context_id="ctx")
        async for event in active.subscribe(request=request):
            received.append(event)
            if event == marker:
                at_gate.set()

    subscriber = asyncio.create_task(subscribe())
    await asyncio.wait_for(at_gate.wait(), 10)
    await _overtake(task_id)
    gate.set()
    await asyncio.wait_for(subscriber, 10)
    await registry.aclose()

    entries = await _journal(task_id)
    assert entries[0][0] == 1 and isinstance(entries[0][1], Task), entries[0]
    followed = entries[0][1]
    stream = DatabaseTaskEventStream(_db_manager.get_engine(), create_table=False, poll_interval_s=0.01)
    async for versioned_event in stream.subscribe(task_id, after=TaskVersion(1)):
        followed = _applied(followed, versioned_event.event)
        if followed.status.state == TaskState.TASK_STATE_COMPLETED:
            break
    return received, followed


async def test_an_active_task_overtaken_before_any_answer_is_stored_completes_it(versioned, execution_scope) -> None:
    """The overtaken chunk ends the section; without the reread's sections it fails the task."""
    task_id = str(uuid.uuid4())
    before = [
        *_start(task_id),
        _thought(task_id, "hmm", first=True),
        _answer(task_id, "one ", append=False),
        _answer(task_id, "two "),
    ]
    after = [_answer(task_id, "three", last=True), _thought(task_id, " ok", first=False), _completed(task_id)]

    received, followed = await asyncio.wait_for(_overtaken_turn(versioned, task_id, before, after), 30)

    chunks = [event for event in received if isinstance(event, TaskArtifactUpdateEvent)]
    assert len(chunks) == 5, "a chunk did not reach the subscriber"
    stored = await _stored(versioned, task_id)
    assert stored.status.state == TaskState.TASK_STATE_COMPLETED
    assert (_texts(_artifact(stored, STREAM)), _texts(_artifact(stored, THINKING))) == ("one two three", "hmm ok")
    assert (_texts(_artifact(followed, STREAM)), _texts(_artifact(followed, THINKING))) == ("one two three", "hmm ok")


async def test_an_active_task_overtaken_mid_section_keeps_it_off_the_answer_before(versioned, execution_scope) -> None:
    task_id = str(uuid.uuid4())
    before = [
        *_start(task_id),
        _answer(task_id, "old", append=False, last=True),
        _answer(task_id, "new ", append=False),
        _answer(task_id, "one "),
    ]
    after = [_answer(task_id, "two", last=True), _completed(task_id)]

    _, followed = await asyncio.wait_for(_overtaken_turn(versioned, task_id, before, after), 30)

    stored = await _stored(versioned, task_id)
    assert stored.status.state == TaskState.TASK_STATE_COMPLETED
    assert _texts(_artifact(stored, STREAM)) == "new one two"
    assert _texts(_artifact(followed, STREAM)) == "new one two"


async def test_an_active_task_whose_status_is_overtaken_mid_section_completes_it(versioned, execution_scope) -> None:
    """The status lands; the chunks after it continue the section the reread carried."""
    task_id = str(uuid.uuid4())
    before = [*_start(task_id), _answer(task_id, "one ", append=False)]
    after = [
        TaskStatusUpdateEvent(task_id=task_id, context_id="ctx", status=TaskStatus(state=TaskState.TASK_STATE_WORKING)),
        _answer(task_id, "two"),
        stream_delta_end(task_id=task_id, context_id="ctx"),
        _completed(task_id),
    ]

    _, followed = await asyncio.wait_for(_overtaken_turn(versioned, task_id, before, after), 30)

    stored = await _stored(versioned, task_id)
    assert stored.status.state == TaskState.TASK_STATE_COMPLETED
    assert _texts(_artifact(stored, STREAM)) == "one two"
    assert _texts(_artifact(followed, STREAM)) == "one two"
