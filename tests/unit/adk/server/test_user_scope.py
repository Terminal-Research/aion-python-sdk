"""What ADK keeps under its ``user_id`` belongs to the conversation's memory owner.

ADK keeps ``user:`` state, ``user:`` artifacts and memory under
``(app_name, user_id)``, apart from any one session. The executor gives ADK
``adk_user_id``: a private caller's owner, in all of that caller's
conversations, and for a conversation through Aion's gateway its state owner
together with its context. These tests run turns of an agent that writes and
reads ``user:`` state and a ``user:`` artifact, and hold the executor to that:
two gateway conversations of one agent never see each other's ``user:``
data, while the participants of one gateway conversation share its session.
"""

from __future__ import annotations

import pytest
from google.adk.events import Event
from google.adk.memory import InMemoryMemoryService
from google.adk.sessions import InMemorySessionService
from google.genai import types

from aion.adk.server.artifacts.backends.a2a import A2AArtifactService
from aion.adk.server.execution.adk_executor import ADKExecutor, adk_user_id
from aion.core.config.models import AgentConfig
from aion.server.agent.adapters import ExecutionConfig, StateScope
from tests.support.adk_user_data import NOTE, NoteKeeper, recalled, say, turn_runtime

AGENT = "agent-1"


def _gateway(owner: str) -> StateScope:
    return StateScope(agent_id=AGENT, owner_scope=owner, gateway=("identity-1", "env-1"))


def _private(owner: str) -> StateScope:
    return StateScope(agent_id=AGENT, owner_scope=owner)


@pytest.fixture
def runtime_context():
    with turn_runtime():
        yield


@pytest.fixture
def sessions() -> InMemorySessionService:
    return InMemorySessionService()


@pytest.fixture
def executor(sessions, runtime_context) -> ADKExecutor:
    return ADKExecutor(
        NoteKeeper(name="keeper"), AgentConfig(path="m:agent"), agent_id=AGENT, session_service=sessions,
        artifact_service=A2AArtifactService(), memory_service=InMemoryMemoryService(),
    )


class TestADKUserId:
    def test_a_private_callers_user_id_is_their_owner_in_every_conversation(self) -> None:
        scope = _private("aion:v1:User:alice")

        assert adk_user_id(scope, "ctx-1") == adk_user_id(scope, "ctx-2") == "aion:v1:User:alice"

    def test_a_gateway_conversations_user_id_is_its_state_owner_and_context(self) -> None:
        alice, bob = _gateway("aion:v1:User:alice"), _gateway("aion:v1:User:bob")

        assert adk_user_id(alice, "ctx-1") == f"{alice.state_owner}:ctx-1"
        assert adk_user_id(alice, "ctx-1") == adk_user_id(bob, "ctx-1")
        assert adk_user_id(alice, "ctx-1") != adk_user_id(alice, "ctx-2")


class TestUserData:
    async def test_two_gateway_conversations_of_one_agent_keep_their_user_data_apart(self, executor) -> None:
        alice, bob = _gateway("aion:v1:User:alice"), _gateway("aion:v1:User:bob")

        assert await say(executor, alice, "ctx-alice", "remember alice-secret") == "kept"

        assert await say(executor, bob, "ctx-bob", "recall") == recalled(None, None, turns=1)
        assert await say(executor, bob, "ctx-bob", "remember bob-secret") == "kept"

        assert await say(executor, alice, "ctx-alice", "recall") == recalled("alice-secret", "alice-secret", turns=2)
        assert await say(executor, bob, "ctx-bob", "recall") == recalled("bob-secret", "bob-secret", turns=3)

    async def test_the_participants_of_one_gateway_conversation_share_its_session_and_user_data(
            self, executor,
    ) -> None:
        alice, bob = _gateway("aion:v1:User:alice"), _gateway("aion:v1:User:bob")

        await say(executor, alice, "ctx-group", "remember for-the-group")

        assert await say(executor, bob, "ctx-group", "recall") == recalled("for-the-group", "for-the-group", turns=2)

    async def test_a_private_callers_user_data_follows_them_into_their_other_conversations(self, executor) -> None:
        carol, dave = _private("aion:v1:User:carol"), _private("aion:v1:User:dave")

        await say(executor, carol, "ctx-1", "remember carol-pref")

        assert await say(executor, carol, "ctx-2", "recall") == recalled("carol-pref", "carol-pref", turns=1)
        assert await say(executor, dave, "ctx-3", "recall") == recalled(None, None, turns=1)


class TestGatewaySessionUnderTheStateOwner:
    """What a gateway conversation kept under the gateway state owner alone is never read; its session is deleted with the context."""

    async def _saved_under_the_state_owner(self, sessions: InMemorySessionService, scope: StateScope, context_id: str):
        session = await sessions.create_session(
            app_name=AGENT, user_id=scope.state_owner, session_id=context_id, state={NOTE: "everyones"},
        )
        await sessions.append_event(
            session,
            Event(author="user", content=types.Content(role="user", parts=[types.Part(text="earlier")])),
        )

    async def test_a_turn_starts_its_own_session(self, executor, sessions) -> None:
        alice = _gateway("aion:v1:User:alice")
        await self._saved_under_the_state_owner(sessions, alice, "ctx-1")

        assert await say(executor, alice, "ctx-1", "recall") == recalled(None, None, turns=1)

    async def test_deleting_the_context_deletes_it_too(self, executor, sessions) -> None:
        alice = _gateway("aion:v1:User:alice")
        await self._saved_under_the_state_owner(sessions, alice, "ctx-1")
        await say(executor, alice, "ctx-1", "recall")

        await executor.delete_state(ExecutionConfig(context_id="ctx-1", state_scope=alice))

        for user_id in (alice.state_owner, adk_user_id(alice, "ctx-1")):
            assert await sessions.get_session(app_name=AGENT, user_id=user_id, session_id="ctx-1") is None
