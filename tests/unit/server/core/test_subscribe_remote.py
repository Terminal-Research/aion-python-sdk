"""Where a subscription read from a task's journal ends.

``AionRequestHandler._subscribe_remote`` keeps a2a-sdk's rule - a ``Message``,
or a ``Task`` or status update in a terminal or interrupted state, ends the
subscription - but for one event: the ``Task`` a2a-sdk journals when it saves
a reply into a waiting task, still in the state it waited in. A ``Task`` in the
interrupted state the task was already in is skipped, neither yielded nor
ending the subscription; the state is the snapshot's, then that of the last
``Task`` or status update read.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from unittest.mock import Mock

import pytest
from a2a.server.cluster import TaskEventStream, TaskVersion, VersionedEvent
from a2a.server.context import ServerCallContext
from a2a.types import Message, Part, Role, Task, TaskState, TaskStatus, TaskStatusUpdateEvent

from aion.server.core.app.handlers.request_handler import AionRequestHandler
from aion.server.tasks.stores import InMemoryTaskStore

TASK_ID = "task-1"
SNAPSHOT_VERSION = 2

WORKING = TaskState.TASK_STATE_WORKING
INPUT = TaskState.TASK_STATE_INPUT_REQUIRED
AUTH = TaskState.TASK_STATE_AUTH_REQUIRED
COMPLETED = TaskState.TASK_STATE_COMPLETED


class _Journal(TaskEventStream):
    """A journal holding ``events``, one version each after the snapshot's."""

    def __init__(self, events: list) -> None:
        self._events = events

    async def publish(self, task_id: str, event: VersionedEvent) -> None:
        del task_id, event

    async def subscribe(
        self, task_id: str, *, after: TaskVersion, context: ServerCallContext | None = None
    ) -> AsyncGenerator[VersionedEvent, None]:
        for offset, event in enumerate(self._events, start=1):
            yield VersionedEvent(event=event, version=TaskVersion(SNAPSHOT_VERSION + offset))

    async def destroy(self, task_id: str) -> None:
        del task_id


def _task(state: TaskState) -> Task:
    return Task(id=TASK_ID, context_id="ctx", status=TaskStatus(state=state))


def _status(state: TaskState) -> TaskStatusUpdateEvent:
    return TaskStatusUpdateEvent(task_id=TASK_ID, context_id="ctx", status=TaskStatus(state=state))


def _message() -> Message:
    return Message(message_id="m-1", task_id=TASK_ID, role=Role.ROLE_AGENT, parts=[Part(text="hello")])


async def _followed(snapshot: TaskState, events: list) -> list:
    card = Mock()
    card.capabilities.streaming = True
    handler = AionRequestHandler(agent_executor=Mock(), task_store=InMemoryTaskStore(), agent_card=card)
    subscription = handler._subscribe_remote(
        TASK_ID, _task(snapshot), TaskVersion(SNAPSHOT_VERSION), _Journal(events), ServerCallContext()
    )
    return [event async for event in subscription][1:]


async def test_the_reply_saved_into_a_waiting_task_neither_reaches_the_client_nor_ends_the_subscription() -> None:
    events = [_task(INPUT), _status(WORKING), _status(COMPLETED), _status(WORKING)]

    assert await _followed(INPUT, events) == events[1:3]


async def test_an_interrupted_task_after_an_active_state_ends_the_subscription() -> None:
    events = [_task(INPUT), _status(WORKING), _task(INPUT), _status(COMPLETED)]

    assert await _followed(INPUT, events) == events[1:3]


async def test_an_interrupted_task_after_an_active_snapshot_ends_the_subscription() -> None:
    events = [_task(INPUT), _status(COMPLETED)]

    assert await _followed(WORKING, events) == events[:1]


async def test_a_task_in_another_interrupted_state_ends_the_subscription() -> None:
    events = [_task(AUTH), _status(COMPLETED)]

    assert await _followed(INPUT, events) == events[:1]


@pytest.mark.parametrize(
    "ending",
    [_status(INPUT), _status(AUTH), _status(COMPLETED), _task(COMPLETED), _message()],
    ids=["input status", "auth status", "terminal status", "terminal task", "message"],
)
async def test_everything_else_ends_the_subscription_as_in_a2a_sdk(ending) -> None:
    events = [ending, _status(WORKING)]

    assert await _followed(INPUT, events) == events[:1]
