"""DeleteContext's framework half on PostgreSQL: the SDK's own checkpointer and session service.

The state is written and deleted by the backends an agent gets on a database
deployment - ``AionAsyncPostgresSaver`` in ``aion_langgraph``,
``AionADKSessionService`` in ``aion_adk`` - under the keys ``StateScope``
gives an execution, and other owners' state beside it survives.
"""

from __future__ import annotations

import uuid
from typing import TypedDict

import pytest
import pytest_asyncio
from google.adk.agents import BaseAgent
from google.adk.sessions import BaseSessionService
from langgraph.graph import END, START, StateGraph

from .postgres_support import POSTGRES_TEST_URL, prepared_database

from aion.adk.server.execution.adk_executor import ADKExecutor, adk_user_id
from aion.adk.server.session.backends.postgres import PostgresBackend as AdkSessions
from aion.core.config.models import AgentConfig
from aion.langgraph.server.checkpoint.backends.postgres import PostgresBackend as LangGraphCheckpoints
from aion.langgraph.server.execution.langgraph_executor import LangGraphExecutor
from aion.server.agent.adapters import ExecutionConfig, StateScope

pytestmark = [
    pytest.mark.skipif(not POSTGRES_TEST_URL, reason="POSTGRES_TEST_URL is not set"),
    pytest.mark.asyncio(loop_scope="module"),
]


class _State(TypedDict):
    turns: int


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def db():
    async with prepared_database() as manager:
        yield manager


def _scopes() -> tuple[StateScope, StateScope]:
    agent = f"agent-{uuid.uuid4()}"
    return (
        StateScope(agent_id=agent, owner_scope="", gateway=("identity", "environment")),
        StateScope(agent_id=agent, owner_scope="bob"),
    )


async def test_langgraph_checkpoints_of_the_context_are_deleted(db):
    graph = StateGraph(_State)
    graph.add_node("turn", lambda state: {"turns": state.get("turns", 0) + 1})
    graph.add_edge(START, "turn")
    graph.add_edge("turn", END)
    compiled = graph.compile(checkpointer=await LangGraphCheckpoints(db).create())
    executor = LangGraphExecutor(compiled, AgentConfig(path="m:graph"))
    deleted, kept = _scopes()

    async def has_state(scope: StateScope, context_id: str) -> bool:
        snapshot = await compiled.aget_state({"configurable": {"thread_id": scope.key_for(context_id)}})
        return bool(snapshot.values)

    for scope, context_id in ((deleted, "ctx"), (kept, "ctx"), (deleted, "other")):
        await compiled.ainvoke({"turns": 0}, {"configurable": {"thread_id": scope.key_for(context_id)}})

    assert await has_state(deleted, "ctx")
    assert executor.supports_state_deletion
    await executor.delete_state(ExecutionConfig(context_id="ctx", state_scope=deleted))
    await executor.delete_state(ExecutionConfig(context_id="ctx", state_scope=deleted))

    assert not await has_state(deleted, "ctx")
    assert await has_state(kept, "ctx")
    assert await has_state(deleted, "other")


async def test_adk_sessions_of_the_context_are_deleted(db):
    sessions: BaseSessionService = await AdkSessions(db).create()
    deleted, kept = _scopes()
    executor = ADKExecutor(
        agent=BaseAgent(name="agent"), config=AgentConfig(path="m:agent"), agent_id=deleted.agent_id,
        session_service=sessions,
    )
    # The deleted gateway conversation has its session and one under its state owner alone.
    owners = [(deleted, adk_user_id(deleted, "ctx")), (deleted, deleted.state_owner), (kept, adk_user_id(kept, "ctx"))]
    for scope, user_id in owners:
        await sessions.create_session(app_name=scope.agent_id, user_id=user_id, session_id="ctx")

    await executor.delete_state(ExecutionConfig(context_id="ctx", state_scope=deleted))
    await executor.delete_state(ExecutionConfig(context_id="ctx", state_scope=deleted))

    async def exists(scope: StateScope, user_id: str) -> bool:
        found = await sessions.get_session(app_name=scope.agent_id, user_id=user_id, session_id="ctx")
        return found is not None

    assert [await exists(scope, user_id) for scope, user_id in owners] == [False, False, True]
