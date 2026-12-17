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

import hashlib

import pytest
from google.adk.events import Event
from google.adk.memory import InMemoryMemoryService
from google.adk.sessions import InMemorySessionService
from google.genai import types

from aion.adk.server.artifacts.backends.a2a import A2AArtifactService
from aion.adk.server.execution.adk_executor import ADK_USER_ID_MAX_LENGTH, ADKExecutor, adk_user_id
from aion.core.config.models import AgentConfig
from aion.server.agent.adapters import ExecutionConfig, StateScope
from tests.support.adk_user_data import NOTE, NoteKeeper, recalled, say, turn_runtime

AGENT = "agent-1"
IDENTITY = "6f1c2a40-0d5e-4b8e-9a51-3c1f2e7d9b10"
EDGE = "0b7e4f3a-62d1-4c59-8f0e-a2c9d14b7e21"


def _gateway(owner: str) -> StateScope:
    return StateScope(agent_id=AGENT, owner_scope=owner, gateway=("identity-1", "env-1"))


def _private(owner: str) -> StateScope:
    return StateScope(agent_id=AGENT, owner_scope=owner)


def _platform_gateway(owner: str = "aion:v1:User:alice") -> StateScope:
    """A gateway conversation's scope with the UUIDs a verified invocation carries."""
    return StateScope(agent_id=AGENT, owner_scope=owner, gateway=(IDENTITY, EDGE))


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


class TestAGatewayKeyThatDoesNotFit:
    """A gateway conversation whose memory owner is longer than ADK's key gets a hash of it."""

    def test_adks_session_tables_hold_the_longest_key(self) -> None:
        shared = pytest.importorskip("google.adk.sessions.schemas.shared")

        assert shared.DEFAULT_MAX_KEY_LENGTH >= ADK_USER_ID_MAX_LENGTH

    def test_a_context_id_of_41_characters_keeps_its_memory_owner(self) -> None:
        scope = _platform_gateway()

        key = adk_user_id(scope, "c" * 41)

        assert key == f"{scope.state_owner}:{'c' * 41}"
        assert len(key) == ADK_USER_ID_MAX_LENGTH

    def test_a_context_id_of_42_characters_is_keyed_by_the_hash_of_its_memory_owner(self) -> None:
        scope = _platform_gateway()
        owner = f"{scope.state_owner}:{'c' * 42}"

        assert adk_user_id(scope, "c" * 42) == "aion.gateway:sha256=" + hashlib.sha256(owner.encode()).hexdigest()

    def test_the_encoded_context_id_is_what_has_to_fit(self) -> None:
        scope = _platform_gateway()

        assert adk_user_id(scope, "c" * 38 + ":").endswith("c%3A")
        assert adk_user_id(scope, "c" * 39 + ":").startswith("aion.gateway:sha256=")

    @pytest.mark.parametrize("length", [42, 64, 128, 300])
    def test_a_hashed_key_fits_and_is_the_same_on_every_call(self, length: int) -> None:
        alice, bob = _platform_gateway("aion:v1:User:alice"), _platform_gateway("aion:v1:User:bob")

        key = adk_user_id(alice, "c" * length)

        assert len(key) == 84 <= ADK_USER_ID_MAX_LENGTH
        assert key == adk_user_id(alice, "c" * length) == adk_user_id(bob, "c" * length)

    def test_context_ids_that_differ_past_the_limit_have_different_keys(self) -> None:
        scope = _platform_gateway()
        shared = "c" * 200

        assert adk_user_id(scope, shared + "a") != adk_user_id(scope, shared + "b")

    def test_long_gateway_coordinates_are_hashed_with_the_context(self) -> None:
        here = StateScope(agent_id=AGENT, owner_scope="alice", gateway=("i" * 80, "e" * 80))
        there = StateScope(agent_id=AGENT, owner_scope="alice", gateway=("i" * 80, "e" * 79 + "f"))

        assert len(adk_user_id(here, "ctx")) == len(adk_user_id(there, "ctx")) == 84
        assert adk_user_id(here, "ctx") != adk_user_id(there, "ctx")

    def test_a_hashed_key_is_no_state_owner_and_no_memory_owner(self) -> None:
        key = adk_user_id(_platform_gateway(), "c" * 42)
        digest = key.removeprefix("aion.gateway:")
        # The nearest a state owner or an unhashed key comes: the hash as a gateway coordinate, or as a caller's name.
        as_identity = StateScope(agent_id=AGENT, owner_scope="alice", gateway=(digest, ""))
        as_coordinates = StateScope(agent_id=AGENT, owner_scope="alice", gateway=tuple(digest.split("=")))
        named_so = _private(key)

        assert key.count(":") == 1
        for scope in (as_identity, as_coordinates, _platform_gateway()):
            assert scope.state_owner.count(":") == 2 and "=" not in scope.state_owner
            assert adk_user_id(scope, "ctx").count(":") == 3
        assert adk_user_id(named_so, "ctx") == f"{key}:ctx"

    def test_a_private_callers_long_owner_is_given_as_it_is(self) -> None:
        owner = "aion:v1:User:" + "a" * 200

        assert adk_user_id(_private(owner), "ctx-1") == owner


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

    async def test_gateway_conversations_with_hashed_keys_keep_their_user_data_apart(self, executor) -> None:
        alice, bob = _platform_gateway("aion:v1:User:alice"), _platform_gateway("aion:v1:User:bob")
        alices, bobs = "a" * 64, "a" * 63 + "b"

        assert await say(executor, alice, alices, "remember alice-secret") == "kept"
        assert await say(executor, bob, bobs, "recall") == recalled(None, None, turns=1)
        assert await say(executor, bob, bobs, "remember bob-secret") == "kept"

        assert await say(executor, alice, alices, "recall") == recalled("alice-secret", "alice-secret", turns=2)
        assert await say(executor, bob, alices, "recall") == recalled("alice-secret", "alice-secret", turns=3)
        assert await say(executor, bob, bobs, "recall") == recalled("bob-secret", "bob-secret", turns=3)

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

    async def test_deleting_a_context_with_a_hashed_key_deletes_both_sessions(self, executor, sessions) -> None:
        alice, context_id = _platform_gateway(), "c" * 64
        await self._saved_under_the_state_owner(sessions, alice, context_id)
        await say(executor, alice, context_id, "recall")
        hashed = adk_user_id(alice, context_id)
        assert await sessions.get_session(app_name=AGENT, user_id=hashed, session_id=context_id) is not None

        await executor.delete_state(ExecutionConfig(context_id=context_id, state_scope=alice))

        for user_id in (alice.state_owner, hashed):
            assert await sessions.get_session(app_name=AGENT, user_id=user_id, session_id=context_id) is None

    async def test_deleting_a_private_context_leaves_a_session_under_a_key_it_never_had(self, executor, sessions) -> None:
        # A caller whose name is another conversation's hashed key: the name is not their ADK user.
        hashed = adk_user_id(_platform_gateway(), "c" * 64)
        named_so = _private(hashed)
        await sessions.create_session(app_name=AGENT, user_id=hashed, session_id="ctx-1")

        await executor.delete_state(ExecutionConfig(context_id="ctx-1", state_scope=named_so))

        assert await sessions.get_session(app_name=AGENT, user_id=hashed, session_id="ctx-1") is not None
