"""A session is written only by the turn that holds its context.

``TurnSessionService`` checks before it stores an event that the turn still
holds its context (``aion.server.tasks.turns``). A turn that lost it - its
task was cancelled elsewhere and another turn took the context - stops before
it writes. A partial event, which no session service stores, is not checked.
"""

from __future__ import annotations

import pytest
from google.adk.events import Event
from google.adk.sessions import InMemorySessionService
from google.genai import types

from aion.adk.server.execution.runner import TurnSessionService
from aion.server.tasks.admission import ContextHolder, InMemoryContextAdmission
from aion.server.tasks.turns import ContextTakenError, ConversationTurns, holding_context

APP, USER = "app", "alice"


def _event(text: str = "Done.", *, partial: bool = False) -> Event:
    return Event(
        author="agent",
        invocation_id="inv-1",
        partial=partial,
        content=types.Content(role="model", parts=[types.Part(text=text)]),
    )


async def _turns(holder: str) -> ConversationTurns:
    """Conversation turns in which ``holder``'s turn holds the context ``ctx``."""
    admission = InMemoryContextAdmission()
    assert await admission.admit("ctx", ContextHolder.private(USER), USER)
    turns = ConversationTurns(admission)
    assert (await turns.take("ctx", holder)).wrote
    return turns


async def _session(sessions: InMemorySessionService):
    return await sessions.create_session(app_name=APP, user_id=USER, session_id="ctx")


async def _stored(sessions: InMemorySessionService) -> list[Event]:
    return (await sessions.get_session(app_name=APP, user_id=USER, session_id="ctx")).events


async def test_the_turn_that_holds_its_context_stores_its_events() -> None:
    sessions = InMemorySessionService()
    session = await _session(sessions)
    turns = await _turns("task-1")

    with holding_context(turns, "ctx", "task-1"):
        await TurnSessionService(sessions).append_event(session, _event())
        await TurnSessionService(sessions).append_events(session, [_event("More.")])

    assert [event.content.parts[0].text for event in await _stored(sessions)] == ["Done.", "More."]


@pytest.mark.parametrize("many", [False, True], ids=["append_event", "append_events"])
async def test_a_turn_that_lost_its_context_stops_before_it_stores(many) -> None:
    sessions = InMemorySessionService()
    session = await _session(sessions)
    service = TurnSessionService(sessions)
    turns = await _turns("task-2")

    with holding_context(turns, "ctx", "task-1"), pytest.raises(ContextTakenError):
        if many:
            await service.append_events(session, [_event()])
        else:
            await service.append_event(session, _event())

    assert await _stored(sessions) == []


async def test_a_partial_event_is_not_checked() -> None:
    sessions = InMemorySessionService()
    session = await _session(sessions)
    turns = await _turns("task-2")

    with holding_context(turns, "ctx", "task-1"):
        await TurnSessionService(sessions).append_event(session, _event(partial=True))

    assert await _stored(sessions) == []
