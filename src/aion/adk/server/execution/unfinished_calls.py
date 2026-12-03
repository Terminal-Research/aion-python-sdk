"""Function calls an earlier turn left without a response, and the responses that close them.

A model asks for a tool with a function call, and ADK writes the tool's
result to the session as a function response with the call's id. Model
services refuse a conversation in which a call has no response before the
next message - OpenAI with HTTP 400 - so a call the session kept and never
answered would fail every later turn of the context. A turn leaves one
behind when it is cancelled while the tool runs, and when the tool raises an
exception. A long-running call, the one a task waits on with a question
(``pause``), is left behind when that task is cancelled, and when another
turn of the context starts while it waits: a waiting task holds no turn. ADK
from 2.12 leaves the calls of the first kind out of its requests to the
model but sends long-running ones; earlier releases send them all.

Before a new invocation the server answers each such call in the session
with an error response (``closing_events``), so the model reads, on every
ADK release, that the tool did not finish, and answers the new message. A
reply to a task whose call a new invocation closed this way runs as a new
turn too. ADK leaves the closed confirmation and credential requests out of
the model's requests, as it leaves out the requests themselves.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from google.adk.events import Event
from google.genai import types

__all__ = ["UNFINISHED_CALL_RESULT", "closing_events", "unanswered_calls"]

UNFINISHED_CALL_RESULT = "The tool call did not finish: the turn that made it ended before the tool returned a result."
"""What the model reads, under ``error``, as the response to a call an earlier turn left without one."""


def unanswered_calls(events: Sequence[Event]) -> list[tuple[Event, list[types.FunctionCall]]]:
    """The calls no function response in ``events`` answers, with the event that made them, oldest first.

    A long-running call (in its event's ``long_running_tool_ids``) counts
    as any other; a call without an id, which no response can name, is
    left out.
    """
    answered = {response.id for event in events for response in event.get_function_responses() if response.id}
    found: list[tuple[Event, list[types.FunctionCall]]] = []
    for event in events:
        if event.partial:
            continue
        calls = [call for call in event.get_function_calls() if call.id and call.id not in answered]
        if calls:
            found.append((event, calls))
    return found


def closing_events(events: Iterable[Event]) -> list[Event]:
    """One event per event that made unanswered calls, holding an error response to each.

    A response event has the author, branch and invocation of the call's
    event, as the function response ADK writes for a tool has: ADK shows a
    model the calls and responses of another agent, or another branch, as
    that agent's, and pairs a response with its call by the call's id.
    """
    return [
        Event(
            invocation_id=event.invocation_id,
            author=event.author,
            branch=event.branch,
            content=types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=call.id,
                            name=call.name,
                            response={"error": UNFINISHED_CALL_RESULT},
                        )
                    )
                    for call in calls
                ],
            ),
        )
        for event, calls in unanswered_calls(list(events))
    ]
