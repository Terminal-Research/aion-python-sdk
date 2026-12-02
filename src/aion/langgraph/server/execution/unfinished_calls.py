"""Tool calls an earlier turn left without a result, and the results that close them.

A model asks for a tool with an ``AIMessage`` whose ``tool_calls`` name the
call, and the tool's result is a ``ToolMessage`` with the call's id. Model
services refuse a conversation in which a call has no result before the next
message - OpenAI with HTTP 400 - so a call the graph saved and never answered
would fail every later turn of the context. A turn leaves one behind when it
is cancelled while the tool runs, when the tool raises an exception
``ToolNode`` does not turn into a result, and when it is cancelled while the
tool waits on ``interrupt()``: the next turn starts the graph over with new
input, and LangGraph drops the interrupt.

Before a new turn the server answers each such call with an error result
(``closing_results``), ahead of the user's message, so the model reads that
the tool did not finish and answers the new message.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.channels.binop import BinaryOperatorAggregate

__all__ = ["UNFINISHED_CALL_RESULT", "appends_messages", "closing_results", "unanswered_tool_calls"]

UNFINISHED_CALL_RESULT = "The tool call did not finish: the turn that made it ended before the tool returned a result."
"""What the model reads as the result of a call an earlier turn left without one."""


def appends_messages(graph: Any) -> bool:
    """Whether the graph's ``messages`` state field adds what a turn writes to it, as ``add_messages`` does.

    Only then does a result written ahead of the user's message follow the
    call it answers. A field without a reducer takes the turn's input in
    place of what it held, and no call is left to answer.
    """
    channels = getattr(graph, "channels", None)
    return isinstance(channels, dict) and isinstance(channels.get("messages"), BinaryOperatorAggregate)


def unanswered_tool_calls(messages: Iterable[Any]) -> list[dict[str, Any]]:
    """The tool calls no ``ToolMessage`` in ``messages`` answers, oldest first.

    A call LangChain could not parse (``invalid_tool_calls``) counts too:
    the chat model integrations send it to the model service as a call all
    the same. A call without an id cannot be answered and is left out.
    """
    calls: dict[str, dict[str, Any]] = {}
    for message in messages:
        if isinstance(message, AIMessage):
            for call in (*message.tool_calls, *message.invalid_tool_calls):
                if call.get("id"):
                    calls[call["id"]] = dict(call)
        elif isinstance(message, ToolMessage):
            calls.pop(message.tool_call_id, None)
    return list(calls.values())


def closing_results(messages: Iterable[Any]) -> list[ToolMessage]:
    """An error result for each call in ``messages`` that has none, in the order of the calls."""
    return [
        ToolMessage(
            content=UNFINISHED_CALL_RESULT,
            tool_call_id=call["id"],
            name=call.get("name"),
            status="error",
        )
        for call in unanswered_tool_calls(messages)
    ]
