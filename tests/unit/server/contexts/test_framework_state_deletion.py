"""DeleteContext's framework half: each executor deletes exactly the state its executions wrote.

The in-memory tests use the same ``StateScope`` keys as a real execution.
The PostgreSQL check verifies that the installed saver supports deletion
before the server tries to delete any state.
"""

from __future__ import annotations

from typing import TypedDict
from unittest.mock import Mock

import pytest
from a2a.utils.errors import UnsupportedOperationError
from google.adk.agents import BaseAgent
from google.adk.events import Event
from google.adk.memory import InMemoryMemoryService
from google.adk.sessions import InMemorySessionService
from google.genai import types
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.store.memory import InMemoryStore

from aion.adk.server.artifacts.backends.a2a import A2AArtifactService
from aion.adk.server.execution.adk_executor import ADKExecutor
from aion.core.config.models import AgentConfig
from aion.langgraph.server.checkpoint.backends.postgres import PostgresBackend
from aion.langgraph.server.execution.langgraph_executor import LangGraphExecutor
from aion.server.agent.adapters import ExecutionConfig, AgentFrameworkExecutor, StateScope

ALICE = StateScope(agent_id="agent", owner_scope="alice")
BOB = StateScope(agent_id="agent", owner_scope="bob")
GATEWAY = StateScope(agent_id="agent", owner_scope="", gateway=("identity", "environment"))


class _State(TypedDict):
    turns: int


def _graph(checkpointer=None, store=None):
    graph = StateGraph(_State)
    graph.add_node("turn", lambda state: {"turns": state.get("turns", 0) + 1})
    graph.add_edge(START, "turn")
    graph.add_edge("turn", END)
    return graph.compile(checkpointer=checkpointer, store=store)


async def _checkpoint(graph, scope: StateScope, context_id: str) -> None:
    await graph.ainvoke({"turns": 0}, {"configurable": {"thread_id": scope.key_for(context_id)}})


async def _has_checkpoint(graph, scope: StateScope, context_id: str) -> bool:
    snapshot = await graph.aget_state({"configurable": {"thread_id": scope.key_for(context_id)}})
    return bool(snapshot.values)


class TestLangGraph:
    async def test_the_contexts_thread_is_deleted_and_nothing_else(self):
        graph = _graph(InMemorySaver())
        executor = LangGraphExecutor(graph, AgentConfig(path="m:graph"))
        for scope, context_id in ((ALICE, "ctx"), (BOB, "ctx"), (ALICE, "other"), (GATEWAY, "ctx")):
            await _checkpoint(graph, scope, context_id)

        await executor.delete_state(ExecutionConfig(context_id="ctx", state_scope=ALICE))
        await executor.delete_state(ExecutionConfig(context_id="ctx", state_scope=GATEWAY))

        assert not await _has_checkpoint(graph, ALICE, "ctx")
        assert not await _has_checkpoint(graph, GATEWAY, "ctx")
        assert await _has_checkpoint(graph, BOB, "ctx")
        assert await _has_checkpoint(graph, ALICE, "other")

    async def test_the_store_outlives_the_context(self):
        """The store is memory across conversations: deleting a context leaves what the graph stored there."""
        store = InMemoryStore()
        graph = _graph(InMemorySaver(), store)
        executor = LangGraphExecutor(graph, AgentConfig(path="m:graph"))
        await _checkpoint(graph, ALICE, "ctx")
        await store.aput(("alice", "notes"), "tea", {"likes": "green tea"})

        await executor.delete_state(ExecutionConfig(context_id="ctx", state_scope=ALICE))

        assert not await _has_checkpoint(graph, ALICE, "ctx")
        kept = await store.aget(("alice", "notes"), "tea")
        assert kept is not None and kept.value == {"likes": "green tea"}

    async def test_deleting_again_is_harmless(self):
        graph = _graph(InMemorySaver())
        executor = LangGraphExecutor(graph, AgentConfig(path="m:graph"))

        await executor.delete_state(ExecutionConfig(context_id="never-used", state_scope=ALICE))

    async def test_a_graph_without_a_checkpointer_has_nothing_to_delete(self):
        executor = LangGraphExecutor(_graph(), AgentConfig(path="m:graph"))

        assert executor.supports_state_deletion
        await executor.delete_state(ExecutionConfig(context_id="ctx", state_scope=ALICE))

    async def test_the_server_postgres_checkpointer_supports_context_deletion(self):
        # The minimum-dependency suite runs without a database. Keep the real
        # saver here because the base class exposes adelete_thread but raises
        # NotImplementedError when a backend has no implementation.
        saver = await PostgresBackend(Mock()).create()
        executor = LangGraphExecutor(_graph(saver), AgentConfig(path="m:graph"))

        assert executor.supports_state_deletion

    def test_a_checkpointer_that_cannot_delete_threads_is_reported(self):
        class _NoDelete(InMemorySaver):
            adelete_thread = BaseCheckpointSaver.adelete_thread

        assert LangGraphExecutor(_graph(InMemorySaver()), AgentConfig(path="m:graph")).supports_state_deletion
        assert not LangGraphExecutor(_graph(_NoDelete()), AgentConfig(path="m:graph")).supports_state_deletion


class TestADK:
    @staticmethod
    def _executor(sessions: InMemorySessionService) -> ADKExecutor:
        return ADKExecutor(
            agent=BaseAgent(name="agent"), config=AgentConfig(path="m:agent"), agent_id="agent", session_service=sessions
        )

    @staticmethod
    async def _session(sessions, scope: StateScope, context_id: str) -> None:
        await sessions.create_session(app_name=scope.agent_id, user_id=scope.state_owner, session_id=context_id)

    @staticmethod
    async def _exists(sessions, scope: StateScope, context_id: str) -> bool:
        found = await sessions.get_session(app_name=scope.agent_id, user_id=scope.state_owner, session_id=context_id)
        return found is not None

    async def test_the_contexts_session_is_deleted_and_nothing_else(self):
        sessions = InMemorySessionService()
        executor = self._executor(sessions)
        for scope, context_id in ((ALICE, "ctx"), (BOB, "ctx"), (GATEWAY, "ctx")):
            await self._session(sessions, scope, context_id)

        await executor.delete_state(ExecutionConfig(context_id="ctx", state_scope=GATEWAY))

        assert not await self._exists(sessions, GATEWAY, "ctx")
        assert await self._exists(sessions, ALICE, "ctx")
        assert await self._exists(sessions, BOB, "ctx")

    async def test_the_contexts_artifacts_are_deleted_and_nothing_else(self):
        """Saved and published artifacts alike: a context used again lists none of the deleted one's."""
        artifacts = A2AArtifactService()
        executor = ADKExecutor(
            agent=BaseAgent(name="agent"),
            config=AgentConfig(path="m:agent"),
            agent_id="agent",
            session_service=InMemorySessionService(),
            artifact_service=artifacts,
        )
        for scope in (ALICE, BOB):
            await artifacts.save_artifact(
                app_name=scope.agent_id,
                user_id=scope.state_owner,
                session_id="ctx",
                filename="saved.txt",
                artifact=types.Part(text="saved"),
            )
            artifacts.remember_published(
                app_name=scope.agent_id,
                user_id=scope.state_owner,
                session_id="ctx",
                filename="published.txt",
                part=types.Part(text="published"),
            )

        try:
            await executor.delete_state(ExecutionConfig(context_id="ctx", state_scope=ALICE))

            assert await artifacts.list_artifact_keys(
                app_name=ALICE.agent_id, user_id=ALICE.state_owner, session_id="ctx"
            ) == []
            assert await artifacts.list_artifact_keys(
                app_name=BOB.agent_id, user_id=BOB.state_owner, session_id="ctx"
            ) == ["published.txt", "saved.txt"]
        finally:
            await artifacts.close()

    async def test_the_memory_outlives_the_context(self):
        """Memory is what the agent keeps across conversations: deleting the session it came from leaves it."""
        sessions = InMemorySessionService()
        memory = InMemoryMemoryService()
        executor = ADKExecutor(
            agent=BaseAgent(name="agent"),
            config=AgentConfig(path="m:agent"),
            agent_id="agent",
            session_service=sessions,
            memory_service=memory,
        )
        session = await sessions.create_session(app_name=ALICE.agent_id, user_id=ALICE.state_owner, session_id="ctx")
        await sessions.append_event(
            session,
            Event(author="user", content=types.Content(role="user", parts=[types.Part(text="I like green tea")])),
        )
        await memory.add_session_to_memory(
            await sessions.get_session(app_name=ALICE.agent_id, user_id=ALICE.state_owner, session_id="ctx")
        )

        await executor.delete_state(ExecutionConfig(context_id="ctx", state_scope=ALICE))

        assert not await self._exists(sessions, ALICE, "ctx")
        found = await memory.search_memory(app_name=ALICE.agent_id, user_id=ALICE.state_owner, query="tea")
        assert [part.text for entry in found.memories for part in entry.content.parts] == ["I like green tea"]

    async def test_a_missing_session_is_not_an_error(self):
        executor = self._executor(InMemorySessionService())

        assert executor.supports_state_deletion
        await executor.delete_state(ExecutionConfig(context_id="never-used", state_scope=ALICE))


async def test_an_executor_that_does_not_implement_deletion_says_so():
    class _Stateless(AgentFrameworkExecutor):
        async def stream(self, context, config=None):  # pragma: no cover - not exercised
            yield None

        async def resume(self, context, config=None):  # pragma: no cover - not exercised
            yield None

    executor = _Stateless()

    assert not executor.supports_state_deletion
    with pytest.raises(UnsupportedOperationError):
        await executor.delete_state(ExecutionConfig(context_id="ctx", state_scope=ALICE))
