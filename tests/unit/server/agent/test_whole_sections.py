"""The answer of an agent that does not stream it: each section of aion:stream-delta as one chunk."""

from __future__ import annotations

import pytest
from a2a.types import Part, Task, TaskArtifactUpdateEvent, TaskState, TaskStatus, TaskStatusUpdateEvent

from aion.core.a2a import ArtifactId
from aion.core.a2a.deltas import stream_delta_chunk, stream_delta_end, thinking_delta
from aion.core.a2a.extensions.messaging import MessageActionPayload
from aion.server.agent.execution.whole_sections import whole_sections

IDS = {"task_id": "task-1", "context_id": "ctx-1"}


def _chunk(text: str, *, append: bool, last: bool = False, routing: MessageActionPayload | None = None):
    return stream_delta_chunk(**IDS, parts=[Part(text=text)], append=append, last_chunk=last, routing=routing)


def _status(state: int) -> TaskStatusUpdateEvent:
    return TaskStatusUpdateEvent(**IDS, status=TaskStatus(state=state))


async def _events(*events):
    for event in events:
        yield event


async def _through(*events) -> list:
    return [event async for event in whole_sections(_events(*events))]


def _deltas(events) -> list[tuple[str, bool, bool]]:
    return [
        ("".join(part.text for part in event.artifact.parts), event.append, event.last_chunk)
        for event in events
        if isinstance(event, TaskArtifactUpdateEvent) and event.artifact.artifact_id == ArtifactId.STREAM_DELTA.value
    ]


async def test_a_section_goes_out_whole_when_it_ends() -> None:
    events = await _through(
        _chunk("It ", append=False),
        _chunk("is ", append=True),
        _chunk("sunny.", append=True),
        stream_delta_end(**IDS),
    )

    assert _deltas(events) == [("It is sunny.", False, True)]


async def test_a_section_that_ends_on_its_last_chunk_goes_out_whole() -> None:
    events = await _through(_chunk("It ", append=False), _chunk("is sunny.", append=True, last=True))

    assert _deltas(events) == [("It is sunny.", False, True)]


async def test_each_section_goes_out_on_its_own() -> None:
    events = await _through(
        _chunk("One", append=False),
        stream_delta_end(**IDS),
        _chunk("Two", append=False),
        _chunk(".", append=True, last=True),
    )

    assert _deltas(events) == [("One", False, True), ("Two.", False, True)]


async def test_a_section_started_over_sends_the_one_before_it_as_it_was() -> None:
    events = await _through(_chunk("Draft", append=False), _chunk("Final", append=False, last=True))

    assert _deltas(events) == [("Draft", False, False), ("Final", False, True)]


async def test_a_section_keeps_its_routing_target() -> None:
    routing = MessageActionPayload(trajectory="direct-message", context_id="D06DM456")
    events = await _through(
        _chunk("Hi ", append=False, routing=routing),
        _chunk("there.", append=True),
        stream_delta_end(**IDS),
    )

    [section] = events
    assert section.artifact.parts[0].text == "Hi there."
    assert [MessageActionPayload.is_part(part) for part in section.artifact.parts] == [False, True]


async def test_other_events_go_out_as_they_come() -> None:
    thought = thinking_delta(**IDS, text="Thinking.")
    working = _status(TaskState.TASK_STATE_WORKING)
    events = await _through(_chunk("It ", append=False), thought, working, _chunk("is.", append=True, last=True))

    assert events[:2] == [thought, working]
    assert _deltas(events[2:]) == [("It is.", False, True)]


@pytest.mark.parametrize(
    "outcome",
    [
        _status(TaskState.TASK_STATE_COMPLETED),
        _status(TaskState.TASK_STATE_INPUT_REQUIRED),
        Task(id="task-1", context_id="ctx-1", status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED)),
    ],
)
async def test_an_open_section_goes_out_before_the_outcome(outcome) -> None:
    events = await _through(_chunk("It ", append=False), _chunk("is.", append=True), outcome)

    assert _deltas(events[:1]) == [("It is.", False, False)]
    assert events[1] is outcome


async def test_an_open_section_goes_out_when_the_events_end() -> None:
    events = await _through(_chunk("It ", append=False), _chunk("is.", append=True))

    assert _deltas(events) == [("It is.", False, False)]


async def test_an_open_section_goes_out_before_the_events_break_off() -> None:
    async def breaking():
        yield _chunk("It ", append=False)
        raise RuntimeError("the model failed")

    received = []
    with pytest.raises(RuntimeError, match="the model failed"):
        async for event in whole_sections(breaking()):
            received.append(event)

    assert _deltas(received) == [("It ", False, False)]


async def test_an_end_mark_with_no_section_open_adds_nothing() -> None:
    events = await _through(_chunk("It is.", append=False, last=True), stream_delta_end(**IDS))

    assert _deltas(events) == [("It is.", False, True)]


async def test_closing_the_sections_closes_the_events() -> None:
    closed = False

    async def events():
        nonlocal closed
        try:
            yield _chunk("It ", append=False, last=True)
            yield _chunk("Never", append=False)
        finally:
            closed = True

    sections = whole_sections(events())
    await anext(sections)
    await sections.aclose()

    assert closed
