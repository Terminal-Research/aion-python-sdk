"""A tool call an earlier turn left without a result is answered before the next turn.

Real graphs with a checkpointer: a model node that calls a tool, the
prebuilt ``ToolNode``, and a model that refuses a conversation in which a
call has no result before the next message, as model services do.
"""

from __future__ import annotations

from typing import Any, TypedDict
from unittest.mock import Mock, patch

import pytest
from a2a.types import Message, Part, Role, TaskState
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from langgraph.types import interrupt

from aion.langgraph.server.execution.langgraph_executor import LangGraphExecutor
from aion.langgraph.server.execution.unfinished_calls import (
    UNFINISHED_CALL_RESULT,
    closing_results,
    unanswered_tool_calls,
)
from aion.server.agent.exceptions import ExecutionError

from ..helpers import make_execution_config, make_mock_request_context

THREAD = "thread-1"


class UnansweredCall(Exception):
    """What the model raises for a call with no result before the next message."""


def _refuse_unanswered_calls(messages: list[Any]) -> None:
    waiting: list[str] = []
    for message in messages:
        if isinstance(message, ToolMessage):
            if message.tool_call_id in waiting:
                waiting.remove(message.tool_call_id)
            continue
        if waiting:
            raise UnansweredCall(f"calls {waiting} have no result")
        if isinstance(message, AIMessage):
            waiting.extend(call["id"] for call in message.tool_calls)


def broken(city: str) -> str:
    """Fail the way a tool's own bug does."""
    raise RuntimeError(f"no weather for {city}")


def ask(city: str) -> str:
    """Ask the user first."""
    return f"asked: {interrupt('Which part of the city?')}"


def fine(city: str) -> str:
    """Answer."""
    return f"sunny in {city}"


def _graph(tool, *, state=MessagesState, seen: list[list[Any]] | None = None):
    """A model that calls ``tool`` on "call" and answers anything else, with the tool node after it."""
    seen = seen if seen is not None else []
    calls = iter(range(100))

    def model(state_values: dict[str, Any]) -> dict[str, Any]:
        messages = list(state_values["messages"])
        seen.append(messages)
        _refuse_unanswered_calls(messages)
        if isinstance(messages[-1], HumanMessage) and messages[-1].text == "call":
            call = {"name": tool.__name__, "args": {"city": "Kyiv"}, "id": f"call-{next(calls)}", "type": "tool_call"}
            return {"messages": [AIMessage(content="", tool_calls=[call])]}
        return {"messages": [AIMessage(content=f"answer to {messages[-1].text}")]}

    builder = StateGraph(state)
    builder.add_node("model", model)
    # The tool's exception fails the run on every langgraph-prebuilt release:
    # by default ToolNode answers every exception itself in the early ones
    # (1.0.0) and only a call's bad arguments in the later ones.
    builder.add_node("tools", ToolNode([tool], handle_tool_errors=False))
    builder.add_edge(START, "model")
    builder.add_conditional_edges("model", tools_condition)
    builder.add_edge("tools", "model")
    return builder.compile(checkpointer=InMemorySaver()), seen


def _context(text: str):
    message = Message(message_id=f"m-{text}", role=Role.ROLE_USER, parts=[Part(text=text)])
    context = make_mock_request_context(task_id="task-1", context_id="ctx-1", message=message)
    context.current_task = None
    context.metadata = {}
    return context


def _config():
    config = make_execution_config(context_id="ctx-1")
    config.require_state_scope.return_value.key_for.return_value = THREAD
    return config


async def _turn(executor: LangGraphExecutor, text: str) -> list:
    with patch.object(executor._result_handler, "handle", return_value=[]):
        return [event async for event in executor.stream(_context(text), _config())]


async def _messages(graph) -> list[Any]:
    return (await graph.aget_state({"configurable": {"thread_id": THREAD}})).values["messages"]


@pytest.fixture(autouse=True)
def _execution_scope():
    from aion.server.agent.execution.scope import clear_execution_scope, init_execution_scope

    init_execution_scope()
    yield
    clear_execution_scope()


class TestUnansweredToolCalls:
    def test_a_call_with_a_result_is_answered(self):
        messages = [
            AIMessage(content="", tool_calls=[{"name": "fine", "args": {}, "id": "c-1"}]),
            ToolMessage(content="ok", tool_call_id="c-1"),
        ]

        assert unanswered_tool_calls(messages) == []

    def test_calls_without_a_result_come_in_their_order(self):
        messages = [
            AIMessage(content="", tool_calls=[
                {"name": "first", "args": {}, "id": "c-1"},
                {"name": "second", "args": {}, "id": "c-2"},
            ]),
            ToolMessage(content="ok", tool_call_id="c-2"),
            AIMessage(content="", tool_calls=[{"name": "third", "args": {}, "id": "c-3"}]),
        ]

        assert [call["id"] for call in unanswered_tool_calls(messages)] == ["c-1", "c-3"]

    def test_a_call_langchain_could_not_parse_counts_too(self):
        message = AIMessage(
            content="",
            invalid_tool_calls=[{"name": "fine", "args": "{not json", "id": "c-1", "error": "bad json"}],
        )

        assert [call["id"] for call in unanswered_tool_calls([message])] == ["c-1"]

    def test_the_closing_result_is_an_error_with_the_call_id_and_name(self):
        message = AIMessage(content="", tool_calls=[{"name": "fine", "args": {}, "id": "c-1"}])

        (result,) = closing_results([HumanMessage(content="hi"), message])

        assert (result.tool_call_id, result.name, result.status) == ("c-1", "fine", "error")
        assert result.content == UNFINISHED_CALL_RESULT


class TestTheNextTurn:
    async def test_after_a_tool_failed_the_model_reads_an_error_result_and_answers(self, caplog):
        graph, seen = _graph(broken)
        executor = LangGraphExecutor(compiled_graph=graph, config=Mock())

        with pytest.raises(ExecutionError, match="no weather for Kyiv"):
            await _turn(executor, "call")
        with caplog.at_level("INFO", logger="aion.langgraph.server.execution.langgraph_executor"):
            events = await _turn(executor, "hello")

        assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
        call, result, hello = seen[-1][1:]
        assert result.tool_call_id == call.tool_calls[0]["id"] and result.status == "error"
        assert result.content == UNFINISHED_CALL_RESULT
        assert hello.text == "hello"
        assert (await _messages(graph))[-1].text == "answer to hello"
        assert f"calls=broken ({result.tool_call_id})" in caplog.text

    async def test_after_a_question_the_user_never_answered_the_next_turn_is_answered(self):
        graph, seen = _graph(ask)
        executor = LangGraphExecutor(compiled_graph=graph, config=Mock())

        asked = await _turn(executor, "call")
        assert asked[-1].status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        events = await _turn(executor, "hello")

        assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
        assert [type(message) for message in seen[-1]] == [HumanMessage, AIMessage, ToolMessage, HumanMessage]
        assert seen[-1][2].content == UNFINISHED_CALL_RESULT

    async def test_a_call_answered_in_its_turn_gets_no_second_result(self):
        graph, seen = _graph(fine)
        executor = LangGraphExecutor(compiled_graph=graph, config=Mock())

        await _turn(executor, "call")
        await _turn(executor, "hello")

        results = [message for message in await _messages(graph) if isinstance(message, ToolMessage)]
        assert [result.content for result in results] == ["sunny in Kyiv"]

    async def test_a_messages_field_without_a_reducer_gets_no_result(self):
        class Replaced(TypedDict):
            messages: list

        graph, seen = _graph(broken, state=Replaced)
        executor = LangGraphExecutor(compiled_graph=graph, config=Mock())

        with pytest.raises(ExecutionError):
            await _turn(executor, "call")
        await _turn(executor, "hello")

        assert [type(message) for message in seen[-1]] == [HumanMessage]
