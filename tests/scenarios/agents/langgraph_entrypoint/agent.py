"""An agent written with LangGraph's Functional API: an ``@entrypoint`` and a ``@task``.

The value the entrypoint returns is what the turn answers with. The latest
user message says what it returns:

    text <words>    the text ``echo: <words>``
    final <words>   ``entrypoint.final`` with the text ``final: <words>`` as
                    its value, saving the words for the next turn
    data <words>    a dict that is not state: ``{"words": [...]}``
    quiet           None
    anything else   the text of a model called in a ``@task``, which
                    streams it: ``native_script``'s answer, ``say <text>``
                    for one
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage
from langgraph.func import entrypoint, task

from tests.scenarios.agents.langgraph_native.graph import ScriptedChatModel

__all__ = ["support", "echo", "final", "words"]

_model = ScriptedChatModel()


def echo(text: str) -> str:
    return f"echo: {text}"


def final(text: str) -> str:
    return f"final: {text}"


def words(text: str) -> dict[str, Any]:
    return {"words": text.split()}


def _latest_user_text(messages: list[BaseMessage]) -> str:
    latest = next(message for message in reversed(messages) if isinstance(message, HumanMessage))
    if isinstance(latest.content, str):
        return latest.content
    return "".join(
        block.get("text", "") for block in latest.content if isinstance(block, dict) and block.get("type") == "text"
    )


@task
async def answer(messages: list[BaseMessage]) -> Any:
    return await _model.ainvoke(messages)


@entrypoint()
async def support(inputs: dict[str, Any], *, previous: Any = None) -> Any:
    messages = inputs["messages"]
    command, _, rest = _latest_user_text(messages).strip().partition(" ")
    if command == "text":
        return echo(rest)
    if command == "final":
        return entrypoint.final(value=final(rest), save=rest)
    if command == "data":
        return words(rest)
    if command == "quiet":
        return None
    reply = await answer(messages)
    return reply.text
