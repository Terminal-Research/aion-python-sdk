"""The value a LangGraph Functional API ``@entrypoint`` returns is the turn's answer.

Text and an ``AIMessage`` are the reply, a dict holding state keys is read
as a node's write to the state, None adds nothing, and any other value is
the ``structured_response`` artifact. A reply a model streamed inside a
``@task`` goes out once, as the stream, and the task's history keeps what
the entrypoint returned. The agents here are real entrypoints with a
scripted model, run through the executor with and without streaming.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import Mock

import pytest
from a2a.types import Message, Part, Role, TaskArtifactUpdateEvent, TaskState, TaskStatusUpdateEvent
from google.protobuf.json_format import MessageToDict
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.func import entrypoint, task
from langgraph.graph import END, START, MessagesState, StateGraph
from pydantic import BaseModel

from aion.core.a2a import A2AOutbox, ArtifactId
from aion.langgraph.server.execution.langgraph_executor import LangGraphExecutor
from aion.langgraph.server.execution.stream_executor import entrypoint_node
from aion.server.agent.adapters.history import StateMessage

from ..helpers import make_execution_config, make_mock_request_context

STREAMED = ["Hel", "lo ", "world"]


class ScriptedModel(BaseChatModel):
    """Answers "Hello world", streamed in three chunks."""

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs: Any) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="".join(STREAMED)))])

    def _stream(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs: Any) -> Iterator[ChatGenerationChunk]:
        for piece in STREAMED:
            yield ChatGenerationChunk(message=AIMessageChunk(content=piece))
        yield ChatGenerationChunk(message=AIMessageChunk(content="", chunk_position="last"))


class Weather(BaseModel):
    city: str
    degrees: int


@pytest.fixture(autouse=True)
def _execution_scope():
    from aion.server.agent.execution.scope import clear_execution_scope, init_execution_scope

    init_execution_scope()
    yield
    clear_execution_scope()


@pytest.fixture(params=[True, False], ids=["streaming", "not-streaming"])
def streaming(request) -> bool:
    return request.param


def _context():
    message = Message(message_id="m-1", role=Role.ROLE_USER, parts=[Part(text="hi")])
    context = make_mock_request_context(task_id="task-1", context_id="ctx-1", message=message)
    context.current_task = None
    context.metadata = {}
    return context


def _config():
    config = make_execution_config(context_id="ctx-1")
    config.require_state_scope.return_value.key_for.return_value = "thread-1"
    return config


async def _turn(graph, streaming: bool = True) -> list:
    agent_config = Mock()
    agent_config.capabilities.streaming = streaming
    executor = LangGraphExecutor(compiled_graph=graph, config=agent_config)
    return [event async for event in executor.stream(_context(), _config())]


def _sent(events: list) -> list[str]:
    """Texts of the messages the client received as they went out."""
    return [
        part.text
        for event in events
        if isinstance(event, TaskStatusUpdateEvent) and event.status.HasField("message")
        and event.status.state == TaskState.TASK_STATE_WORKING
        for part in event.status.message.parts
    ]


def _recorded(events: list) -> list[str]:
    """Texts the task's history keeps without sending them again."""
    return [part.text for event in events if isinstance(event, StateMessage) for part in event.message.parts]


def _streamed(events: list) -> str:
    return "".join(
        part.text
        for event in events
        if isinstance(event, TaskArtifactUpdateEvent) and event.artifact.artifact_id == ArtifactId.STREAM_DELTA.value
        for part in event.artifact.parts
    )


def _structured(events: list) -> list[dict]:
    return [
        MessageToDict(event.artifact.parts[0].data)
        for event in events
        if isinstance(event, TaskArtifactUpdateEvent) and event.artifact.name == "structured_response"
    ]


def _entrypoint(value: Any):
    @entrypoint(checkpointer=InMemorySaver())
    def agent(inputs):
        return value

    return agent


class TestReturnedValue:
    @pytest.mark.parametrize(
        "value",
        [
            "Hello",
            entrypoint.final(value="Hello", save={"turns": 1}),
            AIMessage(content="Hello", id="ai-1"),
            {"messages": [AIMessage(content="Hello", id="ai-1")]},
        ],
        ids=["text", "final", "ai-message", "messages-write"],
    )
    async def test_text_or_a_message_is_the_reply_sent_once(self, value, streaming):
        events = await _turn(_entrypoint(value), streaming)

        assert _sent(events) == ["Hello"]
        assert _structured(events) == []
        assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED

    @pytest.mark.parametrize(
        "value, expected",
        [
            ({"city": "Kyiv", "degrees": 5}, {"city": "Kyiv", "degrees": 5}),
            (Weather(city="Kyiv", degrees=5), {"city": "Kyiv", "degrees": 5}),
            ([1, 2], [1, 2]),
        ],
        ids=["dict", "model", "list"],
    )
    async def test_any_other_value_is_the_structured_response(self, value, expected, streaming):
        events = await _turn(_entrypoint(value), streaming)

        assert _structured(events) == [expected]
        assert _sent(events) == []

    @pytest.mark.parametrize("value", [None, ""], ids=["none", "empty-text"])
    async def test_nothing_to_say_adds_nothing(self, value, streaming):
        events = await _turn(_entrypoint(value), streaming)

        assert _sent(events) == _recorded(events) == _structured(events) == []
        assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED

    async def test_a_returned_outbox_answers_as_a_nodes_write_does(self):
        outbox = A2AOutbox(message=Message(message_id="out-1", role=Role.ROLE_AGENT, parts=[Part(text="From outbox")]))

        events = await _turn(_entrypoint({"a2a_outbox": outbox}))

        assert [part.text for event in events if isinstance(event, Message) for part in event.parts] == ["From outbox"]
        assert _structured(events) == []

    async def test_each_turn_answers_with_what_it_returned(self):
        turns = iter(["first", "second"])

        @entrypoint(checkpointer=InMemorySaver())
        def agent(inputs):
            return next(turns)

        assert _sent(await _turn(agent)) == ["first"]
        assert _sent(await _turn(agent)) == ["second"]


class TestReplyStreamedInATask:
    @staticmethod
    def _agent(returns):
        model = ScriptedModel()

        @task
        def ask(messages):
            return model.invoke(messages)

        @entrypoint(checkpointer=InMemorySaver())
        def agent(inputs):
            return returns(ask(inputs["messages"]).result())

        return agent

    @pytest.mark.parametrize(
        "returns", [lambda reply: reply.text, lambda reply: reply], ids=["text", "ai-message"]
    )
    async def test_the_streamed_reply_is_recorded_and_not_sent_again(self, returns):
        events = await _turn(self._agent(returns))

        assert _streamed(events) == "Hello world"
        assert _sent(events) == []
        assert _recorded(events) == ["Hello world"]

    async def test_the_history_keeps_the_text_the_entrypoint_returned(self):
        events = await _turn(self._agent(lambda reply: reply.text.upper()))

        assert _streamed(events) == "Hello world"
        assert _sent(events) == []
        assert _recorded(events) == ["HELLO WORLD"]

    @pytest.mark.parametrize(
        "returns", [lambda reply: reply.text, lambda reply: reply], ids=["text", "ai-message"]
    )
    async def test_without_streaming_the_reply_is_sent(self, returns):
        events = await _turn(self._agent(returns), streaming=False)

        assert _streamed(events) == ""
        assert _sent(events) == ["Hello world"]


class TestEntrypointNode:
    def test_names_the_node_an_entrypoint_runs_as(self):
        assert entrypoint_node(_entrypoint("Hello")) == "agent"

    def test_a_state_graph_has_none(self):
        builder = StateGraph(MessagesState)
        builder.add_node("only", lambda state: {})
        builder.add_edge(START, "only")
        builder.add_edge("only", END)

        assert entrypoint_node(builder.compile()) is None
