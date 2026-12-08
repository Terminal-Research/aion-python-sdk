"""``ClusterTaskOutcomes``: the outcome of a task, read from a2a-sdk's versioned store and the task's event stream."""

from __future__ import annotations

import asyncio
from typing import AsyncGenerator, Optional

import pytest
from a2a.server.cluster import StoredTask, TaskEventStream, TaskVersion, VersionedEvent, VersionedTaskStore
from a2a.types import Task, TaskArtifactUpdateEvent, TaskState, TaskStatus, TaskStatusUpdateEvent

from aion.server.tasks.outcomes import ClusterTaskOutcomes

TASK_ID = "task-1"


def task(state: TaskState) -> Task:
    return Task(id=TASK_ID, context_id="ctx-1", status=TaskStatus(state=state))


def status(state: TaskState) -> TaskStatusUpdateEvent:
    return TaskStatusUpdateEvent(task_id=TASK_ID, context_id="ctx-1", status=TaskStatus(state=state))


class Store(VersionedTaskStore):
    """Holds one stored task, or none."""

    def __init__(self, stored: Optional[StoredTask]) -> None:
        self.stored = stored
        self.reads: list[tuple[str, object]] = []

    async def get(self, task_id, context):
        self.reads.append((task_id, context))
        return self.stored

    async def save(self, task, *, event, prev, prev_version, context):  # pragma: no cover - not used
        raise NotImplementedError

    async def list(self, params, context):  # pragma: no cover - not used
        raise NotImplementedError

    async def delete(self, task_id, context):  # pragma: no cover - not used
        raise NotImplementedError


class Stream(TaskEventStream):
    """Yields the events a test gives it, then waits; records what it was asked to follow and whether it closed."""

    def __init__(self, *events: VersionedEvent) -> None:
        self.events = list(events)
        self.subscriptions: list[tuple[str, TaskVersion]] = []
        self.closed = False

    async def publish(self, task_id, event) -> None:  # pragma: no cover - not used
        raise NotImplementedError

    async def subscribe(self, task_id, *, after) -> AsyncGenerator[VersionedEvent, None]:
        self.subscriptions.append((task_id, after))
        try:
            for event in self.events:
                yield event
            await asyncio.Event().wait()
        finally:
            self.closed = True

    async def destroy(self, task_id) -> None:  # pragma: no cover - not used
        raise NotImplementedError


async def test_a_task_stored_with_its_outcome_is_not_followed() -> None:
    stream = Stream()
    outcomes = ClusterTaskOutcomes(Store(StoredTask(task(TaskState.TASK_STATE_CANCELED), TaskVersion(4))), stream)

    assert await outcomes.wait(TASK_ID) == TaskState.TASK_STATE_CANCELED
    assert stream.subscriptions == []


async def test_a_running_task_is_followed_from_the_version_read_to_its_outcome() -> None:
    stream = Stream(
        VersionedEvent(event=status(TaskState.TASK_STATE_WORKING), version=TaskVersion(5)),
        VersionedEvent(
            event=TaskArtifactUpdateEvent(task_id=TASK_ID, context_id="ctx-1"), version=TaskVersion(6)
        ),
        VersionedEvent(event=status(TaskState.TASK_STATE_INPUT_REQUIRED), version=TaskVersion(7)),
        VersionedEvent(event=status(TaskState.TASK_STATE_CANCELED), version=TaskVersion(8)),
    )
    store = Store(StoredTask(task(TaskState.TASK_STATE_WORKING), TaskVersion(4)))

    assert await ClusterTaskOutcomes(store, stream).wait(TASK_ID) == TaskState.TASK_STATE_CANCELED
    assert store.reads == [(TASK_ID, None)], "read as the server, not as one caller"
    assert stream.subscriptions == [(TASK_ID, TaskVersion(4))]
    assert stream.closed


async def test_an_outcome_carried_by_a_task_snapshot_counts() -> None:
    stream = Stream(VersionedEvent(event=task(TaskState.TASK_STATE_FAILED), version=TaskVersion(2)))

    outcome = await ClusterTaskOutcomes(Store(StoredTask(task(TaskState.TASK_STATE_WORKING), TaskVersion(1))), stream).wait(
        TASK_ID
    )

    assert outcome == TaskState.TASK_STATE_FAILED


async def test_a_task_not_stored_yet_is_followed_from_its_first_event() -> None:
    stream = Stream(VersionedEvent(event=status(TaskState.TASK_STATE_CANCELED), version=TaskVersion(1)))

    assert await ClusterTaskOutcomes(Store(None), stream).wait(TASK_ID) == TaskState.TASK_STATE_CANCELED
    assert stream.subscriptions == [(TASK_ID, TaskVersion.MISSING)]


async def test_a_stream_that_ends_without_an_outcome_says_so() -> None:
    class Ending(Stream):
        async def subscribe(self, task_id, *, after):
            self.subscriptions.append((task_id, after))
            yield VersionedEvent(event=status(TaskState.TASK_STATE_WORKING), version=TaskVersion(2))

    outcomes = ClusterTaskOutcomes(Store(StoredTask(task(TaskState.TASK_STATE_WORKING), TaskVersion(1))), Ending())

    assert await outcomes.wait(TASK_ID) is None


async def test_following_stops_when_the_waiter_is_cancelled() -> None:
    stream = Stream()
    waiting = asyncio.create_task(
        ClusterTaskOutcomes(Store(StoredTask(task(TaskState.TASK_STATE_WORKING), TaskVersion(1))), stream).wait(TASK_ID)
    )
    await asyncio.sleep(0.01)

    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    assert stream.closed
