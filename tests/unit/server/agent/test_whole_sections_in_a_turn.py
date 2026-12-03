"""An agent that does not stream its answer: the request executor joins each section before the client sees it."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from a2a.server.agent_execution import RequestContext
from a2a.server.context import ServerCallContext
from a2a.types import Part, Task, TaskArtifactUpdateEvent, TaskState, TaskStatus, TaskStatusUpdateEvent

from aion.core.a2a import ArtifactId
from aion.core.a2a.deltas import stream_delta_chunk, stream_delta_end
from aion.core.runtime.context import AionRuntimeContext, AionRuntimeContextRegistry
from aion.server.a2a.response_extensions import ResponseServiceParameters
from aion.server.agent.execution.context.providers import RequestScopeRuntimeContextProvider
from aion.server.agent.execution.request_executor import AionAgentRequestExecutor
from tests.support.executors import FakeFrameworkExecutor, request_executor
from tests.unit.support.events import RecordingQueue

TASK_ID, CONTEXT_ID = "task-1", "context-1"
IDS = {"task_id": TASK_ID, "context_id": CONTEXT_ID}


@pytest.fixture(autouse=True)
def runtime_context():
    AionRuntimeContextRegistry.set_provider(RequestScopeRuntimeContextProvider())
    AionRuntimeContextRegistry.set_current_context(AionRuntimeContext())
    yield
    AionRuntimeContextRegistry.set_current_context(None)
    AionRuntimeContextRegistry.clear_provider()


async def _answer(context):
    yield stream_delta_chunk(**IDS, parts=[Part(text="It ")], append=False)
    yield stream_delta_chunk(**IDS, parts=[Part(text="is sunny.")], append=True)
    yield stream_delta_end(**IDS)
    yield TaskStatusUpdateEvent(**IDS, status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED))


async def _deltas(*, streaming: bool) -> list[tuple[str, bool, bool]]:
    queue = RecordingQueue()
    executor = request_executor(FakeFrameworkExecutor(resume=_answer), streaming=streaming)
    task = Task(id=TASK_ID, context_id=CONTEXT_ID, status=TaskStatus(state=TaskState.TASK_STATE_WORKING))
    context = RequestContext(ServerCallContext(), task_id=TASK_ID, context_id=CONTEXT_ID, task=task)
    with patch.object(
        AionAgentRequestExecutor, "_setup_runtime_context", AsyncMock(return_value=ResponseServiceParameters())
    ):
        await executor.execute(context, queue)
    return [
        ("".join(part.text for part in event.artifact.parts), event.append, event.last_chunk)
        for event in queue.events
        if isinstance(event, TaskArtifactUpdateEvent) and event.artifact.artifact_id == ArtifactId.STREAM_DELTA.value
    ]


async def test_an_agent_that_streams_sends_each_chunk() -> None:
    assert await _deltas(streaming=True) == [("It ", False, False), ("is sunny.", True, False), ("", True, True)]


async def test_an_agent_that_does_not_stream_sends_the_section_whole() -> None:
    assert await _deltas(streaming=False) == [("It is sunny.", False, True)]
