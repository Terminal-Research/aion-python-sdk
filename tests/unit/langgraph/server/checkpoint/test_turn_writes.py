"""A graph's checkpoints are written only by the turn that holds its context.

The server's checkpointers, and the copy of a graph's own checkpointer the
server serves it with, check before every checkpoint and pending write that
the turn still holds its context (``aion.server.tasks.turns``). A turn that
lost it - its task was cancelled elsewhere and another turn took the
context - stops before it writes.
"""

from __future__ import annotations

from typing import TypedDict

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from aion.langgraph.server.checkpoint.backends.memory import AionInMemorySaver
from aion.langgraph.server.checkpoint.files import linking_files
from aion.server.tasks.admission import ContextHolder, InMemoryContextAdmission
from aion.server.tasks.turns import ContextTakenError, ConversationTurns, holding_context

CONFIG = {"configurable": {"thread_id": "ctx"}}


class State(TypedDict, total=False):
    note: str


def _graph(checkpointer):
    graph = StateGraph(State)
    graph.add_node("answer", lambda state: {"note": "done"})
    graph.add_edge(START, "answer")
    graph.add_edge("answer", END)
    return graph.compile(checkpointer=checkpointer)


def _checkpoints(saver: InMemorySaver) -> int:
    """How many checkpoints the saver holds, in every thread and namespace."""
    return sum(len(saved) for thread in saver.storage.values() for saved in thread.values())


async def _turns(holder: str) -> ConversationTurns:
    """Conversation turns in which ``holder``'s turn holds the context ``ctx``."""
    admission = InMemoryContextAdmission()
    assert await admission.admit("ctx", ContextHolder.private("alice"), "alice")
    turns = ConversationTurns(admission)
    assert (await turns.take("ctx", holder)).wrote
    return turns


@pytest.mark.parametrize("saver", [AionInMemorySaver, lambda: linking_files(InMemorySaver())], ids=["server", "own"])
async def test_the_turn_that_holds_its_context_writes_its_checkpoints(saver) -> None:
    checkpointer = saver()
    turns = await _turns("task-1")

    with holding_context(turns, "ctx", "task-1"):
        await _graph(checkpointer).ainvoke({}, CONFIG)

    assert _checkpoints(checkpointer) > 0


@pytest.mark.parametrize("saver", [AionInMemorySaver, lambda: linking_files(InMemorySaver())], ids=["server", "own"])
async def test_a_turn_that_lost_its_context_stops_before_it_writes(saver) -> None:
    checkpointer = saver()
    turns = await _turns("task-2")

    with holding_context(turns, "ctx", "task-1"), pytest.raises(ContextTakenError):
        await _graph(checkpointer).ainvoke({}, CONFIG)

    assert _checkpoints(checkpointer) == 0
    assert not checkpointer.writes
