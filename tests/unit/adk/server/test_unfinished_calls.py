"""A function call an earlier turn left without a response is answered before the next invocation.

The pure part on hand-made events, and the server's own ADK executor on the
in-memory services with a model that refuses a conversation in which a call
has no response before the next message, as model services do.
"""

from __future__ import annotations

from typing import Optional
from unittest.mock import Mock

import pytest
from a2a.types import Message, Part, Role, Task, TaskState, TaskStatusUpdateEvent
from google.adk.agents import LlmAgent
from google.adk.events import Event
from google.adk.memory import InMemoryMemoryService
from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.adk.sessions import InMemorySessionService
from google.adk.tools.long_running_tool import LongRunningFunctionTool
from google.genai import types

from aion.adk.server.artifacts.backends.a2a import A2AArtifactService
from aion.adk.server.execution import pause
from aion.adk.server.execution.adk_executor import LONG_RUNNING_UNSUPPORTED, ADKExecutor
from aion.adk.server.execution.pause import waiting_call
from aion.adk.server.execution.unfinished_calls import UNFINISHED_CALL_RESULT, closing_events, unanswered_calls
from aion.core.config.models import AgentConfig
from aion.core.exceptions import TaskFailedError
from aion.core.runtime.context.models import AionRuntimeContext
from aion.core.runtime.context.registry import AionRuntimeContextRegistry
from aion.server.agent.adapters import ExecutionConfig, StateScope
from aion.server.agent.exceptions import ExecutionError
from aion.server.agent.execution.context.providers import RequestScopeRuntimeContextProvider


resumes_replies = pytest.mark.skipif(
    not pause.LONG_RUNNING_REPLIES_RESUME,
    reason="google-adk before 2.0 does not resume a run with the reply to a long-running call: the server fails the pause",
)
"""For a test that needs a task waiting on a ``LongRunningFunctionTool``: google-adk 2.0 or later."""


def _call_event(*call_ids: str, author: str = "agent", long_running: Optional[set[str]] = None, **fields) -> Event:
    parts = [
        types.Part(function_call=types.FunctionCall(id=call_id, name=f"tool-{call_id}", args={}))
        for call_id in call_ids
    ]
    return Event(
        invocation_id=fields.pop("invocation_id", "inv-1"),
        author=author,
        content=types.Content(role="model", parts=parts),
        long_running_tool_ids=long_running,
        **fields,
    )


def _response_event(call_id: str) -> Event:
    response = types.FunctionResponse(id=call_id, name=f"tool-{call_id}", response={"result": "ok"})
    content = types.Content(role="user", parts=[types.Part(function_response=response)])
    return Event(invocation_id="inv-1", author="agent", content=content)


class TestUnansweredCalls:
    def test_a_call_with_a_response_is_answered(self):
        assert unanswered_calls([_call_event("c-1"), _response_event("c-1")]) == []

    def test_a_long_running_call_no_reply_answered_is_unanswered_too(self):
        made = _call_event("c-1", long_running={"c-1"})

        assert [(event.id, [call.id for call in calls]) for event, calls in unanswered_calls([made])] == [
            (made.id, ["c-1"]),
        ]

    def test_a_partial_event_is_left_out(self):
        assert unanswered_calls([_call_event("c-1", partial=True)]) == []

    def test_calls_without_a_response_come_with_their_event_oldest_first(self):
        first = _call_event("c-1", "c-2")
        second = _call_event("c-3")

        found = unanswered_calls([first, _response_event("c-2"), second])

        assert [(event.id, [call.id for call in calls]) for event, calls in found] == [
            (first.id, ["c-1"]),
            (second.id, ["c-3"]),
        ]

    def test_the_closing_event_answers_each_call_with_an_error_as_the_caller(self):
        made = _call_event("c-1", "c-2", author="helper", branch="root.helper", invocation_id="inv-7")

        (closing,) = closing_events([made])

        assert (closing.author, closing.branch, closing.invocation_id) == ("helper", "root.helper", "inv-7")
        assert closing.content.role == "user"
        assert [(response.id, response.name, response.response) for response in closing.get_function_responses()] == [
            ("c-1", "tool-c-1", {"error": UNFINISHED_CALL_RESULT}),
            ("c-2", "tool-c-2", {"error": UNFINISHED_CALL_RESULT}),
        ]


class UnansweredCall(Exception):
    """What the model raises for a call with no response before the next message."""


def _refuse_unanswered_calls(contents: list[types.Content]) -> None:
    waiting: list[str] = []
    for content in contents:
        for part in content.parts or []:
            if part.function_response is not None:
                if part.function_response.id in waiting:
                    waiting.remove(part.function_response.id)
            elif waiting:
                raise UnansweredCall(f"calls {waiting} have no response")
            elif part.function_call is not None:
                waiting.append(part.function_call.id)


class CallingLlm(BaseLlm):
    """Calls the agent's one tool on "call" and answers anything else; may refuse unanswered calls."""

    model: str = "calling"
    tool: str = ""
    strict: bool = True
    requests: list = []

    async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
        contents = list(llm_request.contents or [])
        self.requests.append(contents)
        if self.strict:
            _refuse_unanswered_calls(contents)
        last = contents[-1].parts[-1]
        if last.text == "call":
            call = types.FunctionCall(id=f"call-{len(self.requests)}", name=self.tool, args={"city": "Kyiv"})
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(function_call=call)]))
            return
        said = last.text if last.text is not None else str(last.function_response.response)
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=f"answer to {said}")]))


def broken(city: str) -> str:
    """Fail the way a tool's own bug does."""
    raise RuntimeError(f"no weather for {city}")


def ask_later(city: str) -> None:
    """Ask the user; the answer arrives later, as this call's response."""
    return None


@pytest.fixture
def runtime():
    AionRuntimeContextRegistry.set_provider(RequestScopeRuntimeContextProvider())
    AionRuntimeContextRegistry.set_current_context(AionRuntimeContext())
    yield
    AionRuntimeContextRegistry.set_current_context(None)
    AionRuntimeContextRegistry.clear_provider()


def _executor(tool, *, strict: bool = True) -> tuple[ADKExecutor, CallingLlm, InMemorySessionService]:
    model = CallingLlm(tool=getattr(tool, "name", None) or tool.__name__, strict=strict, requests=[])
    sessions = InMemorySessionService()
    executor = ADKExecutor(
        LlmAgent(name="agent", model=model, tools=[tool]),
        AgentConfig(path="m:agent"),
        agent_id="agent",
        session_service=sessions,
        artifact_service=A2AArtifactService(),
        memory_service=InMemoryMemoryService(),
    )
    return executor, model, sessions


async def _turn(executor: ADKExecutor, turn: int, text: str) -> list:
    """Send ``text`` as a new task of the context."""
    config = ExecutionConfig(
        task_id=f"t-{turn}", context_id="ctx-1", state_scope=StateScope(agent_id="agent", owner_scope="owner")
    )
    request = Mock(
        task_id=f"t-{turn}", context_id="ctx-1",
        message=Message(message_id=f"m-{turn}", role=Role.ROLE_USER, parts=[Part(text=text)]),
        current_task=None,
    )
    return [event async for event in executor.stream(request, config)]


async def _reply(executor: ADKExecutor, paused: list, text: str) -> list:
    """Send ``text`` as the reply to the task that ``paused`` left waiting with a question."""
    question = [event for event in paused if isinstance(event, TaskStatusUpdateEvent)][-1]
    task = Task(id=question.task_id, context_id="ctx-1", status=question.status)
    config = ExecutionConfig(
        task_id=task.id, context_id="ctx-1", state_scope=StateScope(agent_id="agent", owner_scope="owner")
    )
    request = Mock(
        task_id=task.id, context_id="ctx-1",
        message=Message(message_id=f"reply-{task.id}", role=Role.ROLE_USER, parts=[Part(text=text)]),
        current_task=task,
    )
    return [event async for event in executor.resume(request, config)]


def _end(events: list) -> TaskState:
    return [event for event in events if isinstance(event, TaskStatusUpdateEvent)][-1].status.state


class TestTheNextTurn:
    async def test_after_a_tool_failed_the_model_reads_an_error_response_and_answers(self, runtime, caplog):
        executor, model, _ = _executor(broken)

        with pytest.raises(ExecutionError, match="no weather for Kyiv"):
            await _turn(executor, 0, "call")
        with caplog.at_level("INFO", logger="aion.adk.server.execution.adk_executor"):
            events = await _turn(executor, 1, "hello")

        assert _end(events) == TaskState.TASK_STATE_COMPLETED
        call, response, hello = model.requests[-1][1:]
        assert response.parts[0].function_response.id == call.parts[0].function_call.id
        assert response.parts[0].function_response.response == {"error": UNFINISHED_CALL_RESULT}
        assert hello.parts[0].text == "hello"
        assert f"calls=broken ({call.parts[0].function_call.id})" in caplog.text

    @resumes_replies
    async def test_a_new_task_answers_a_call_that_waits_for_the_user_with_an_error(self, runtime):
        executor, model, sessions = _executor(LongRunningFunctionTool(func=ask_later))

        paused = await _turn(executor, 0, "call")
        assert _end(paused) == TaskState.TASK_STATE_INPUT_REQUIRED
        events = await _turn(executor, 1, "hello")

        assert _end(events) == TaskState.TASK_STATE_COMPLETED
        call, response, hello = model.requests[-1][1:]
        assert response.parts[0].function_response.id == call.parts[0].function_call.id
        assert response.parts[0].function_response.response == {"error": UNFINISHED_CALL_RESULT}
        assert hello.parts[0].text == "hello"
        session = await sessions.get_session(app_name="agent", user_id="owner", session_id="ctx-1")
        assert waiting_call(session.events) is None

    @resumes_replies
    async def test_the_reply_to_the_waiting_task_answers_its_call(self, runtime):
        executor, model, _ = _executor(LongRunningFunctionTool(func=ask_later))

        paused = await _turn(executor, 0, "call")
        events = await _reply(executor, paused, "yes")

        assert _end(events) == TaskState.TASK_STATE_COMPLETED
        answer = model.requests[-1][-1].parts[0].function_response
        assert answer.name == "ask_later" and answer.response == {"result": "yes"}

    @resumes_replies
    async def test_a_reply_to_a_task_whose_call_a_new_task_answered_is_a_new_turn(self, runtime):
        executor, model, _ = _executor(LongRunningFunctionTool(func=ask_later))

        paused = await _turn(executor, 0, "call")
        await _turn(executor, 1, "hello")
        events = await _reply(executor, paused, "yes")

        assert _end(events) == TaskState.TASK_STATE_COMPLETED
        assert model.requests[-1][-1].parts[-1].text == "yes"


class TestALostReply:
    """Before google-adk 2.0 the reply to a long-running call would be lost: the pause fails the task instead."""

    async def test_the_pause_fails_the_task_with_its_reason_and_the_next_turn_answers_the_call(
            self, runtime, monkeypatch
    ):
        monkeypatch.setattr(pause, "LONG_RUNNING_REPLIES_RESUME", False)
        executor, model, sessions = _executor(LongRunningFunctionTool(func=ask_later))

        with pytest.raises(ExecutionError) as failed:
            await _turn(executor, 0, "call")
        events = await _turn(executor, 1, "hello")

        reason = failed.value.__cause__
        assert isinstance(reason, TaskFailedError) and str(reason) == LONG_RUNNING_UNSUPPORTED
        assert _end(events) == TaskState.TASK_STATE_COMPLETED
        call, response, hello = model.requests[-1][1:]
        assert response.parts[0].function_response.id == call.parts[0].function_call.id
        assert response.parts[0].function_response.response == {"error": UNFINISHED_CALL_RESULT}
        assert hello.parts[0].text == "hello"
        session = await sessions.get_session(app_name="agent", user_id="owner", session_id="ctx-1")
        assert waiting_call(session.events) is None
