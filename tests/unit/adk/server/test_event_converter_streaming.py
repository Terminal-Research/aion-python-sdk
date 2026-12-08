"""What an ADK model's SSE stream becomes on the wire.

Under ``StreamingMode.SSE`` a model call yields partial events, one per
chunk, and then one non-partial event with the whole answer, the one ADK
keeps in its session. The partial ones are the chunks of a section of
``aion:stream-delta`` the client renders as they come; the non-partial one
ends the section with the end mark - one empty part with ``lastChunk`` - and
its text is the reply the task keeps in its history (``StateMessage``),
without sending it again. An ``after_model_callback`` that made it another
text changes that reply, not the section. The next model call opens a
section of its own. The streamed text is never a live message. A thought
goes to ``aion:thinking-delta`` and leaves the section open.

The sub-agents of a ``ParallelAgent`` stream at once, each on a branch of its
own, and their events arrive interleaved. The task has one streamed answer at
a time, so the streams take turns: the one that started first goes out live,
the other waits with all its events and follows as a section of its own.

A model call that fails while it streams leaves its section unfinished. The
response an ``on_model_error_callback`` gives in its place, which the server's
plugin marks, is a message and does not end that section.
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

from a2a.types import Role, TaskArtifactUpdateEvent, TaskState, TaskStatusUpdateEvent
from google.adk.agents import BaseAgent, LlmAgent
from google.adk.events import Event
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions import InMemorySessionService
from google.genai import types

from aion.adk.authoring.invocation import emit_thinking
from aion.adk.server.constants import MODEL_ERROR_ANSWER_KEY
from aion.adk.server.execution.adk_executor import ADKExecutor
from aion.adk.server.execution.event_converter import ADKToA2AEventConverter
from aion.adk.server.execution.runner import build_runner
from aion.adk.server.execution.stream_executor import ADKStreamExecutor, ADKStreamResult
from aion.core.a2a import ArtifactId
from aion.server.agent.adapters.history import StateMessage


def _event(*parts: types.Part, partial: bool, custom_metadata: dict | None = None) -> Event:
    return Event(
        author="agent",
        content=types.Content(role="model", parts=list(parts)),
        partial=partial,
        custom_metadata=custom_metadata,
    )


def _text(text: str, *, partial: bool = True, custom_metadata: dict | None = None) -> Event:
    return _event(types.Part(text=text), partial=partial, custom_metadata=custom_metadata)


def _thought(text: str, metadata: dict | None = None) -> Event:
    emitted: list[Event] = []
    emit_thinking(emitted.append, text, metadata=metadata)
    return emitted[0]


def _converter() -> ADKToA2AEventConverter:
    return ADKToA2AEventConverter(task_id="task-1", context_id="ctx-1")


async def _convert(*events: Event, converter: ADKToA2AEventConverter | None = None) -> list:
    converter = converter or _converter()
    converted = []
    for event in events:
        converted += await converter.convert(event)
    return converted


def _deltas(events) -> list[tuple[str, bool, bool]]:
    """Each aion:stream-delta event as (text, append, last_chunk)."""
    return [
        ("".join(part.text for part in event.artifact.parts), event.append, event.last_chunk)
        for event in events
        if isinstance(event, TaskArtifactUpdateEvent)
        and event.artifact.artifact_id == ArtifactId.STREAM_DELTA.value
    ]


def _thoughts(events) -> list[TaskArtifactUpdateEvent]:
    return [
        event
        for event in events
        if isinstance(event, TaskArtifactUpdateEvent)
        and event.artifact.artifact_id == ArtifactId.THINKING_DELTA.value
    ]


def _messages(events) -> list[str]:
    """The text of each message that goes to the client."""
    return [
        "".join(part.text for part in event.status.message.parts)
        for event in events
        if isinstance(event, TaskStatusUpdateEvent) and event.status.HasField("message")
    ]


def _replies(events) -> list[str]:
    """The text of each reply the task keeps without sending it to the client."""
    return ["".join(part.text for part in event.message.parts) for event in events if isinstance(event, StateMessage)]


async def test_partial_events_stream_and_the_aggregate_event_ends_the_section() -> None:
    events = await _convert(_text("It "), _text("is sunny."), _text("It is sunny.", partial=False))

    assert _deltas(events) == [("It ", False, False), ("is sunny.", True, False), ("", True, True)]
    assert _messages(events) == []
    assert _replies(events) == ["It is sunny."]


async def test_the_reply_of_a_section_is_a_new_agent_message_after_its_end_mark() -> None:
    events = await _convert(
        _text("It "), _text("is sunny."), _text("It is sunny.", partial=False, custom_metadata={"lane": "weather"})
    )

    end, reply = events[-2:]
    assert isinstance(end, TaskArtifactUpdateEvent) and end.last_chunk
    assert isinstance(reply, StateMessage)
    message = reply.message
    assert (message.task_id, message.context_id, message.role) == ("task-1", "ctx-1", Role.ROLE_AGENT)
    assert uuid.UUID(message.message_id)
    assert dict(message.metadata) == {"lane": "weather"}
    assert list(message.extensions) == []


async def test_the_end_mark_is_one_empty_part_without_metadata() -> None:
    events = await _convert(_text("It "), _text("is sunny."), _text("It is sunny.", partial=False))

    end = [event for event in events if isinstance(event, TaskArtifactUpdateEvent)][-1]
    assert [part.text for part in end.artifact.parts] == [""]
    assert not end.artifact.HasField("metadata")
    assert end.artifact.name == "Stream Delta"


async def test_an_aggregate_with_other_text_is_the_reply_and_the_section_keeps_the_stream() -> None:
    """An after_model_callback changed the whole response: the task keeps the text the session keeps."""
    events = await _convert(_text("Call "), _text("555-0100."), _text("Call [redacted].", partial=False))

    assert _deltas(events) == [("Call ", False, False), ("555-0100.", True, False), ("", True, True)]
    assert _messages(events) == []
    assert _replies(events) == ["Call [redacted]."]


async def test_an_aggregate_without_text_leaves_the_streamed_text() -> None:
    call = types.Part(function_call=types.FunctionCall(name="lookup", args={}))
    events = await _convert(_text("Looking it up."), _event(call, partial=False))

    assert _deltas(events) == [("Looking it up.", False, False), ("", True, True)]
    assert _replies(events) == []


async def test_every_chunk_carries_the_agents_metadata() -> None:
    events = await _convert(
        _text("It ", custom_metadata={"lane": "weather"}),
        _text("is sunny.", custom_metadata={"lane": "weather"}),
        _text("It is sunny.", partial=False),
    )

    assert [dict(event.artifact.metadata) for event in events[:2]] == [{"lane": "weather"}] * 2


async def test_a_file_beside_the_streamed_text_goes_out_and_the_reply_keeps_both() -> None:
    """The file did not stream: it is sent, and the reply under the same ID keeps it with the text."""
    image = types.Part(inline_data=types.Blob(data=b"png-bytes", mime_type="image/png"))
    events = await _convert(_text("Here it is."), _event(types.Part(text="Here it is."), image, partial=False))

    assert _deltas(events) == [("Here it is.", False, False), ("", True, True)]
    [status] = [event for event in events if isinstance(event, TaskStatusUpdateEvent)]
    [reply] = [event for event in events if isinstance(event, StateMessage)]
    assert events.index(status) < events.index(reply)
    assert [part.WhichOneof("content") for part in status.status.message.parts] == ["raw"]
    assert [part.WhichOneof("content") for part in reply.message.parts] == ["text", "raw"]
    assert reply.message.message_id == status.status.message.message_id


async def test_an_aggregate_event_without_text_ends_the_section() -> None:
    call = types.Part(function_call=types.FunctionCall(name="get_weather", args={}))
    events = await _convert(_text("Checking"), _text("..."), _event(call, partial=False))

    assert _deltas(events)[-1] == ("", True, True)
    assert _messages(events) == []


async def test_the_next_model_call_opens_a_new_section() -> None:
    events = await _convert(
        _text("Checking."),
        _event(
            types.Part(text="Checking."),
            types.Part(function_call=types.FunctionCall(name="get_weather", args={})),
            partial=False,
        ),
        _text("Sunny."),
    )

    assert _deltas(events) == [("Checking.", False, False), ("", True, True), ("Sunny.", False, False)]
    assert _messages(events) == []


async def test_a_reply_that_did_not_stream_is_a_message() -> None:
    events = await _convert(_text("It is sunny.", partial=False))

    assert _messages(events) == ["It is sunny."]
    assert events[0].status.state == TaskState.TASK_STATE_WORKING
    assert _deltas(events) == []
    assert _replies(events) == []


async def test_a_reply_after_a_closed_section_is_a_message() -> None:
    events = await _convert(
        _text("It is sunny."),
        _text("It is sunny.", partial=False),
        _text("Anything else?", partial=False),
    )

    assert _deltas(events) == [("It is sunny.", False, False), ("", True, True)]
    assert _replies(events) == ["It is sunny."]
    assert _messages(events) == ["Anything else?"]


async def test_a_thought_is_one_text_part_of_the_thinking_artifact() -> None:
    events = await _convert(_thought("Looking up the forecast", metadata={"step": "lookup"}))

    assert len(events) == 1
    thought = _thoughts(events)[0]
    assert [part.text for part in thought.artifact.parts] == ["Looking up the forecast"]
    assert thought.artifact.name == "Thinking Delta"
    assert thought.artifact.metadata["step"] == "lookup"
    assert thought.append is True
    assert thought.last_chunk is False


async def test_a_thought_without_text_produces_nothing() -> None:
    assert await _convert(_thought("")) == []


async def test_a_thought_does_not_end_the_open_section() -> None:
    events = await _convert(
        _text("It "),
        _thought("Looking up the forecast"),
        _text("is sunny."),
        _text("It is sunny.", partial=False),
    )

    assert _deltas(events) == [("It ", False, False), ("is sunny.", True, False), ("", True, True)]
    assert len(_thoughts(events)) == 1
    assert events[1].artifact.artifact_id == ArtifactId.THINKING_DELTA.value
    assert _messages(events) == []


async def test_finalize_stream_closes_an_open_section_with_the_end_mark() -> None:
    converter = _converter()
    await _convert(_text("It ", custom_metadata={"lane": "weather"}), _text("is sunny."), converter=converter)

    events = await converter.finalize_stream()

    assert _deltas(events) == [("", True, True)]
    assert _messages(events) == []


async def test_finalize_stream_without_an_open_section_produces_nothing() -> None:
    converter = _converter()
    await _convert(_text("It is sunny."), _text("It is sunny.", partial=False), converter=converter)

    assert await converter.finalize_stream() == []
    assert await _converter().finalize_stream() == []


async def test_the_executor_closes_the_section_before_the_terminal_status() -> None:
    converter = _converter()
    await _convert(_text("It "), _text("is sunny."), converter=converter)
    executor = ADKExecutor(
        agent=BaseAgent(name="agent"), config=MagicMock(), agent_id="agent", session_service=MagicMock(),
        artifact_service=MagicMock(),
    )
    session = MagicMock()
    session.state = {}

    events = [
        event
        async for event in executor._finalize(
            ADKStreamResult(), converter, session, MagicMock(), "task-1", "ctx-1"
        )
    ]

    assert _deltas(events) == [("", True, True)]
    assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
    assert not events[-1].status.HasField("message")
    assert len(events) == 2


async def test_a_thread_streaming_an_iterator_ends_with_the_end_mark_and_keeps_the_reply() -> None:
    """Thread.post() with an async iterator, through the converter as the executor would carry it.

    The whole text the thread sends after the chunks is the event the session
    keeps: the task keeps it in its history, with the section's target, and
    does not send it again.
    """
    from aion.adk.authoring.invocation.thread import Thread
    from aion.core.a2a.extensions.messaging import MessageActionPayload

    emitted: list[Event] = []
    thread = Thread(
        context=MagicMock(),
        context_id="C123",
        parent_context_id=None,
        network="Slack",
        default_reply_target="C123",
    )

    async def answer():
        yield "It "
        yield "is sunny."

    routing = MessageActionPayload(trajectory="conversation", context_id="C123")
    with patch("aion.adk.authoring.invocation.thread.get_adk_emitter", return_value=emitted.append):
        await thread.post(answer(), target=routing)
    converter = _converter()
    events = await _convert(*emitted, converter=converter)

    assert _deltas(events) == [("It ", False, False), ("is sunny.", True, False), ("", True, True)]
    assert _messages(events) == []
    [reply] = [event for event in events if isinstance(event, StateMessage)]
    assert [part.text for part in reply.message.parts if not MessageActionPayload.is_part(part)] == ["It is sunny."]
    assert reply.message.parts[-1] == routing.to_part()
    assert await converter.finalize_stream() == []


async def test_a_partial_thought_streams_nothing() -> None:
    events = await _convert(_event(types.Part(text="hmm", thought=True), partial=True))

    assert events == []


async def test_a_function_response_is_not_a_message() -> None:
    response = _event(
        types.Part(function_response=types.FunctionResponse(name="get_weather", response={"result": "sunny"})),
        partial=False,
    )

    assert _messages(await _convert(response)) == []


async def test_a_partial_event_that_completes_the_turn_ends_the_section_itself() -> None:
    """``turn_complete`` on a chunk is the agent marking its last one: no end mark follows it."""
    from google.adk.events import Event
    from google.genai import types

    from aion.adk.server.execution.event_converter import ADKToA2AEventConverter

    converter = ADKToA2AEventConverter(task_id="t-1", context_id="c-1")

    def chunk(text: str, *, last: bool = False) -> Event:
        return Event(
            author="agent",
            content=types.Content(role="model", parts=[types.Part(text=text)]),
            partial=True,
            turn_complete=True if last else None,
        )

    first = await converter.convert(chunk("a "))
    last = await converter.convert(chunk("b", last=True))

    assert [(e.append, e.last_chunk) for e in first + last] == [(False, False), (True, True)]
    assert await converter.finalize_stream() == []


def _of(branch: str, text: str, *, partial: bool = True) -> Event:
    """An event of one sub-agent of a ParallelAgent: its own author and branch."""
    return Event(
        author=branch,
        branch=f"both.{branch}",
        content=types.Content(role="model", parts=[types.Part(text=text)]),
        partial=partial,
    )


async def test_two_agents_streaming_at_once_go_out_one_after_the_other() -> None:
    """The first to start streams live; the other follows whole, and neither text is sent twice."""
    events = await _convert(
        _of("left", "left0 "),
        _of("right", "right0 "),
        _of("left", "left1"),
        _of("right", "right1"),
        _of("left", "left0 left1", partial=False),
        _of("right", "right0 right1", partial=False),
    )

    assert _deltas(events) == [
        ("left0 ", False, False),
        ("left1", True, False),
        ("", True, True),
        ("right0 ", False, False),
        ("right1", True, False),
        ("", True, True),
    ]
    assert _messages(events) == []
    assert _replies(events) == ["left0 left1", "right0 right1"]


async def test_a_waiting_agent_still_streaming_becomes_the_live_one() -> None:
    converter = _converter()

    events = await _convert(
        _of("left", "left"),
        _of("right", "right0 "),
        _of("left", "left", partial=False),
        converter=converter,
    )
    assert _deltas(events) == [("left", False, False), ("", True, True), ("right0 ", False, False)]

    events = await _convert(_of("right", "right1"), _of("right", "right0 right1", partial=False), converter=converter)
    assert _deltas(events) == [("right1", True, False), ("", True, True)]


async def test_the_agent_that_finishes_first_still_waits_its_turn() -> None:
    """Order is by who started: the stream that began second goes out second, though it ended first."""
    events = await _convert(
        _of("left", "left0 "),
        _of("right", "right"),
        _of("right", "right", partial=False),
        _of("left", "left1"),
        _of("left", "left0 left1", partial=False),
    )

    assert [text for text, _, _ in _deltas(events) if text] == ["left0 ", "left1", "right"]
    assert _messages(events) == []
    assert _replies(events) == ["left0 left1", "right"]


async def test_a_whole_answer_beside_a_running_stream_is_a_message_and_leaves_the_section_alone() -> None:
    """An agent that does not stream answers next to one that does: its text is its own, not the section's."""
    events = await _convert(
        _of("left", "left0 "),
        _of("right", "right whole", partial=False),
        _of("left", "left1"),
        _of("left", "left0 left1", partial=False),
    )

    assert _deltas(events) == [("left0 ", False, False), ("left1", True, False), ("", True, True)]
    assert _messages(events) == ["right whole"]
    assert _replies(events) == ["left0 left1"]


async def test_a_thought_of_a_waiting_agent_goes_out_at_once() -> None:
    thought = _thought("Looking it up.")
    thought.author, thought.branch = "right", "both.right"

    events = await _convert(_of("left", "left0 "), _of("right", "right0 "), thought)

    assert len(_thoughts(events)) == 1
    assert _deltas(events) == [("left0 ", False, False)]


async def test_an_agent_left_waiting_goes_out_when_the_run_ends() -> None:
    converter = _converter()
    await _convert(_of("left", "left"), _of("right", "right"), converter=converter)

    events = await converter.finalize_stream()

    assert _deltas(events) == [("", True, True), ("right", False, False), ("", True, True)]


ANSWERS_FAILED_CALL = {MODEL_ERROR_ANSWER_KEY: True}


async def test_the_answer_given_in_place_of_a_failed_call_is_a_message_and_leaves_its_section_unfinished() -> None:
    events = await _convert(
        _text("Hel"),
        _text("lo wo"),
        _text("Sorry, try again.", partial=False, custom_metadata=ANSWERS_FAILED_CALL),
    )

    assert _deltas(events) == [("Hel", False, False), ("lo wo", True, False)]
    assert _messages(events) == ["Sorry, try again."]
    assert _replies(events) == []
    [message] = [event.status.message for event in events if isinstance(event, TaskStatusUpdateEvent)]
    assert not message.metadata


async def test_an_agent_waiting_behind_a_failed_call_goes_out_after_the_answer_given_in_its_place() -> None:
    answer = _of("left", "Sorry, try again.", partial=False)
    answer.custom_metadata = ANSWERS_FAILED_CALL

    events = await _convert(
        _of("left", "Hel"),
        _of("right", "right0 "),
        answer,
        _of("right", "right1"),
        _of("right", "right0 right1", partial=False),
    )

    assert _deltas(events) == [
        ("Hel", False, False),
        ("right0 ", False, False),
        ("right1", True, False),
        ("", True, True),
    ]
    assert _messages(events) == ["Sorry, try again."]
    assert _replies(events) == ["right0 right1"]


async def test_a_waiting_agent_whose_call_failed_keeps_its_section_unfinished_when_its_turn_comes() -> None:
    answer = _of("right", "Sorry, try again.", partial=False)
    answer.custom_metadata = ANSWERS_FAILED_CALL

    events = await _convert(
        _of("left", "left0 "),
        _of("right", "Hel"),
        answer,
        _of("left", "left0 ", partial=False),
    )

    assert _deltas(events) == [("left0 ", False, False), ("", True, True), ("Hel", False, False)]
    assert _messages(events) == ["Sorry, try again."]
    assert _replies(events) == ["left0 "]


class _DropsMidStream(BaseLlm):
    """Streams part of an answer and fails."""

    model: str = "drops-mid-stream"

    async def generate_content_async(self, llm_request, stream=False):
        for piece in ("Hel", "lo wo"):
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=piece)]), partial=True)
        raise ConnectionError("stream dropped")


def _sorry(callback_context, llm_request, error) -> LlmResponse:
    return LlmResponse(content=types.Content(role="model", parts=[types.Part(text="Sorry, try again.")]))


async def test_a_real_run_sends_the_answer_an_on_model_error_callback_gives_as_a_message() -> None:
    """ADK's Runner under the server's plugin: the answer is marked, in the session too."""
    sessions = InMemorySessionService()
    agent = LlmAgent(name="writer", model=_DropsMidStream(), on_model_error_callback=_sorry)
    runner = build_runner(agent, app_name="agent-1", session_service=sessions, artifact_service=None)
    converter = _converter()
    session = await sessions.create_session(app_name="agent-1", user_id="user-1")

    events = [
        event
        async for event in ADKStreamExecutor(runner, converter).execute(
            user_id="user-1",
            session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text="hi")]),
        )
    ]
    events += await converter.finalize_stream()

    assert _deltas(events) == [("Hel", False, False), ("lo wo", True, False)]
    assert _messages(events) == ["Sorry, try again."]
    session = await sessions.get_session(app_name="agent-1", user_id="user-1", session_id=session.id)
    [answer] = [event for event in session.events if event.author == "writer" and event.content]
    assert answer.custom_metadata == ANSWERS_FAILED_CALL
