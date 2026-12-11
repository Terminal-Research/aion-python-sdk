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

from collections.abc import AsyncGenerator
from typing import Optional
from unittest.mock import Mock

import pytest
from a2a.types import Message, Part, Role
from google.adk.agents import BaseAgent
from google.adk.events import Event, EventActions
from google.adk.memory import InMemoryMemoryService
from google.adk.sessions import InMemorySessionService
from google.genai import types
from typing_extensions import override

from aion.adk.server.artifacts.backends.a2a import A2AArtifactService
from aion.adk.server.execution.adk_executor import ADKExecutor, adk_user_id
from aion.core.config.models import AgentConfig
from aion.core.runtime.context.models import AionRuntimeContext
from aion.core.runtime.context.registry import AionRuntimeContextRegistry
from aion.server.agent.adapters import ExecutionConfig, StateScope
from aion.server.agent.execution.context.providers import RequestScopeRuntimeContextProvider

AGENT = "agent-1"
NOTE = "user:note"
PROFILE = "user:profile.txt"


def _gateway(owner: str) -> StateScope:
    return StateScope(agent_id=AGENT, owner_scope=owner, gateway=("identity-1", "env-1"))


def _private(owner: str) -> StateScope:
    return StateScope(agent_id=AGENT, owner_scope=owner)


class _NoteKeeper(BaseAgent):
    """``remember <text>`` keeps the text in ``user:`` state and a ``user:`` artifact; anything else reads them back."""

    @override
    async def _run_async_impl(self, ctx) -> AsyncGenerator[Event, None]:
        text = ctx.user_content.parts[0].text
        if text.startswith("remember "):
            note = text.removeprefix("remember ")
            await ctx.artifact_service.save_artifact(
                app_name=ctx.app_name,
                user_id=ctx.user_id,
                session_id=ctx.session.id,
                filename=PROFILE,
                artifact=types.Part(text=note),
            )
            yield Event(
                author=self.name,
                invocation_id=ctx.invocation_id,
                actions=EventActions(state_delta={NOTE: note}),
                content=types.Content(role="model", parts=[types.Part(text="kept")]),
            )
            return
        artifact = await ctx.artifact_service.load_artifact(
            app_name=ctx.app_name, user_id=ctx.user_id, session_id=ctx.session.id, filename=PROFILE
        )
        turns = len([event for event in ctx.session.events if event.author == "user"])
        answer = f"state={ctx.session.state.get(NOTE)} artifact={artifact.text if artifact else None} turns={turns}"
        yield Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            content=types.Content(role="model", parts=[types.Part(text=answer)]),
        )


@pytest.fixture
def runtime_context():
    AionRuntimeContextRegistry.set_provider(RequestScopeRuntimeContextProvider())
    AionRuntimeContextRegistry.set_current_context(AionRuntimeContext())
    yield
    AionRuntimeContextRegistry.set_current_context(None)
    AionRuntimeContextRegistry.clear_provider()


@pytest.fixture
def sessions() -> InMemorySessionService:
    return InMemorySessionService()


@pytest.fixture
def executor(sessions, runtime_context) -> ADKExecutor:
    return ADKExecutor(
        _NoteKeeper(name="keeper"), AgentConfig(path="m:agent"), agent_id=AGENT, session_service=sessions,
        artifact_service=A2AArtifactService(), memory_service=InMemoryMemoryService(),
    )


_turns = 0


async def _say(executor: ADKExecutor, scope: StateScope, context_id: str, text: str) -> Optional[str]:
    """Run one turn of ``scope`` in ``context_id``; the agent's last answer."""
    global _turns
    _turns += 1
    task_id = f"t-{_turns}"
    request = Mock(
        task_id=task_id,
        context_id=context_id,
        message=Message(message_id=f"m-{_turns}", role=Role.ROLE_USER, parts=[Part(text=text)]),
        current_task=None,
    )
    config = ExecutionConfig(task_id=task_id, context_id=context_id, state_scope=scope)
    answers = [
        part.text
        for event in [event async for event in executor.stream(request, config)]
        if getattr(event, "status", None) is not None and event.status.HasField("message")
        for part in event.status.message.parts
        if part.text
    ]
    return answers[-1] if answers else None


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

        assert await _say(executor, alice, "ctx-alice", "remember alice-secret") == "kept"

        assert await _say(executor, bob, "ctx-bob", "recall") == "state=None artifact=None turns=1"
        assert await _say(executor, alice, "ctx-alice", "recall") == (
            "state=alice-secret artifact=alice-secret turns=2"
        )

    async def test_the_participants_of_one_gateway_conversation_share_its_session_and_user_data(
            self, executor,
    ) -> None:
        alice, bob = _gateway("aion:v1:User:alice"), _gateway("aion:v1:User:bob")

        await _say(executor, alice, "ctx-group", "remember for-the-group")

        assert await _say(executor, bob, "ctx-group", "recall") == (
            "state=for-the-group artifact=for-the-group turns=2"
        )

    async def test_a_private_callers_user_data_follows_them_into_their_other_conversations(self, executor) -> None:
        carol, dave = _private("aion:v1:User:carol"), _private("aion:v1:User:dave")

        await _say(executor, carol, "ctx-1", "remember carol-pref")

        assert await _say(executor, carol, "ctx-2", "recall") == "state=carol-pref artifact=carol-pref turns=1"
        assert await _say(executor, dave, "ctx-3", "recall") == "state=None artifact=None turns=1"


class TestGatewaySessionUnderTheStateOwner:
    """A gateway conversation's session under the gateway state owner alone is never read, and is deleted with the context."""

    async def _saved_under_the_state_owner(self, sessions: InMemorySessionService, scope: StateScope, context_id: str):
        session = await sessions.create_session(app_name=AGENT, user_id=scope.state_owner, session_id=context_id)
        await sessions.append_event(
            session,
            Event(author="user", content=types.Content(role="user", parts=[types.Part(text="earlier")])),
        )

    async def test_a_turn_starts_its_own_session(self, executor, sessions) -> None:
        alice = _gateway("aion:v1:User:alice")
        await self._saved_under_the_state_owner(sessions, alice, "ctx-1")

        assert await _say(executor, alice, "ctx-1", "recall") == "state=None artifact=None turns=1"

    async def test_deleting_the_context_deletes_it_too(self, executor, sessions) -> None:
        alice = _gateway("aion:v1:User:alice")
        await self._saved_under_the_state_owner(sessions, alice, "ctx-1")
        await _say(executor, alice, "ctx-1", "recall")

        await executor.delete_state(ExecutionConfig(context_id="ctx-1", state_scope=alice))

        for user_id in (alice.state_owner, adk_user_id(alice, "ctx-1")):
            assert await sessions.get_session(app_name=AGENT, user_id=user_id, session_id="ctx-1") is None
