"""``user:`` state and ``user:`` artifacts of gateway conversations, with the sessions in PostgreSQL.

google-adk's session service keeps ``user:`` state in a table of its own,
one row per ``(app_name, user_id)``, apart from the session's row. The turns
here run through the executor on the server's session service, as callers
whose scope the server builds from a verified invocation: two participants
in two conversations of one agent identity at one edge environment, the
gateway's coordinates and the contexts UUIDs as the platform gives them.

The tables keep ``user_id`` in 128 characters. A gateway conversation's key
with a UUID context takes 123; one whose context ID makes it longer is keyed
by a hash (``adk_user_id``), and runs the same.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from a2a.server.owner_resolver import resolve_user_scope
from google.adk.events import Event
from google.adk.memory import InMemoryMemoryService
from google.adk.sessions import BaseSessionService
from google.genai import types
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from aion.adk.server.artifacts.backends.a2a import A2AArtifactService
from aion.adk.server.execution.adk_executor import ADKExecutor, adk_user_id
from aion.adk.server.session.backends.postgres import AionADKSessionService
from aion.core.config.models import AgentConfig
from aion.db.postgres.utils import convert_pg_url
from aion.server.agent.adapters import ExecutionConfig, StateScope
from tests.integration.adk.server.postgres_turns import participant, private
from tests.support.adk_user_data import NOTE, NoteKeeper, recalled, say, turn_runtime

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")

pytestmark = pytest.mark.skipif(not POSTGRES_TEST_URL, reason="POSTGRES_TEST_URL is not set")

AGENT = "agent-1"


def _scope(caller) -> StateScope:
    return StateScope.for_call(AGENT, caller, resolve_user_scope)


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[BaseSessionService]:
    schema = f"adk_user_scope_{uuid.uuid4().hex[:12]}"
    engine = create_async_engine(convert_pg_url(POSTGRES_TEST_URL, driver="psycopg"))
    try:
        service = AionADKSessionService(engine=engine, schema=schema)
        await service.setup()
        yield service
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


@pytest.fixture
def executor(sessions) -> ADKExecutor:
    with turn_runtime():
        yield ADKExecutor(
            NoteKeeper(name="keeper"), AgentConfig(path="m:agent"), agent_id=AGENT, session_service=sessions,
            artifact_service=A2AArtifactService(), memory_service=InMemoryMemoryService(),
        )


async def test_two_gateway_conversations_of_one_agent_keep_their_user_data_apart(executor) -> None:
    alice, bob = _scope(participant("alice")), _scope(participant("bob"))
    alices, bobs = str(uuid.uuid4()), str(uuid.uuid4())
    assert alice.state_owner == bob.state_owner

    assert await say(executor, alice, alices, "remember alice-secret") == "kept"

    assert await say(executor, bob, bobs, "recall") == recalled(None, None, turns=1)
    assert await say(executor, bob, bobs, "remember bob-secret") == "kept"

    assert await say(executor, alice, alices, "recall") == recalled("alice-secret", "alice-secret", turns=2)
    assert await say(executor, bob, bobs, "recall") == recalled("bob-secret", "bob-secret", turns=3)


@pytest.mark.parametrize("length", [42, 64, 128])
async def test_gateway_conversations_whose_key_does_not_fit_keep_their_user_data_apart(
        executor, sessions, length: int,
) -> None:
    alice, bob = _scope(participant("alice")), _scope(participant("bob"))
    alices, bobs = "a" * length, "a" * (length - 1) + "b"
    assert len(f"{alice.state_owner}:{alices}") > 128

    assert await say(executor, alice, alices, "remember alice-secret") == "kept"

    assert await say(executor, bob, bobs, "recall") == recalled(None, None, turns=1)
    assert await say(executor, bob, bobs, "remember bob-secret") == "kept"

    assert await say(executor, alice, alices, "recall") == recalled("alice-secret", "alice-secret", turns=2)
    assert await say(executor, bob, bobs, "recall") == recalled("bob-secret", "bob-secret", turns=3)

    await executor.delete_state(ExecutionConfig(context_id=alices, state_scope=alice))

    assert await sessions.get_session(app_name=AGENT, user_id=adk_user_id(alice, alices), session_id=alices) is None
    assert await sessions.get_session(app_name=AGENT, user_id=adk_user_id(bob, bobs), session_id=bobs) is not None


async def test_the_participants_of_one_gateway_conversation_share_its_session_and_user_data(executor) -> None:
    alice, bob = _scope(participant("alice")), _scope(participant("bob"))
    context_id = str(uuid.uuid4())

    await say(executor, alice, context_id, "remember for-the-group")

    assert await say(executor, bob, context_id, "recall") == recalled("for-the-group", "for-the-group", turns=2)


async def test_a_private_callers_user_data_follows_them_into_their_other_conversations(executor) -> None:
    carol, dave = _scope(private("carol")), _scope(private("dave"))

    await say(executor, carol, str(uuid.uuid4()), "remember carol-pref")

    assert await say(executor, carol, str(uuid.uuid4()), "recall") == recalled("carol-pref", "carol-pref", turns=1)
    assert await say(executor, dave, str(uuid.uuid4()), "recall") == recalled(None, None, turns=1)


async def test_what_a_gateway_conversation_kept_under_its_state_owner_alone_is_not_read(executor, sessions) -> None:
    alice = _scope(participant("alice"))
    context_id = str(uuid.uuid4())
    earlier = await sessions.create_session(
        app_name=AGENT, user_id=alice.state_owner, session_id=context_id, state={NOTE: "everyones"},
    )
    await sessions.append_event(
        earlier, Event(author="user", content=types.Content(role="user", parts=[types.Part(text="earlier")]))
    )

    assert await say(executor, alice, context_id, "recall") == recalled(None, None, turns=1)

    await executor.delete_state(ExecutionConfig(context_id=context_id, state_scope=alice))

    for user_id in (alice.state_owner, adk_user_id(alice, context_id)):
        assert await sessions.get_session(app_name=AGENT, user_id=user_id, session_id=context_id) is None
