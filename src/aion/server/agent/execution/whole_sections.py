"""The answer's sections whole, for an agent that does not stream its answer.

An agent whose ``capabilities.streaming`` is false answers in whole sections
of ``aion:stream-delta``: its framework does not stream the model's answer,
and a section the agent's own code streams - ``Thread.reply`` with an
iterator, an ADK agent's partial events - reaches the task as one chunk,
once it has ended. The task and its push subscribers see the text the
section ends with, not every chunk on the way.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from a2a.types import Task, TaskArtifactUpdateEvent, TaskState, TaskStatusUpdateEvent

from aion.core.a2a.deltas import join_stream_delta
from aion.core.a2a.enums import ArtifactId

__all__ = ["whole_sections"]

_RUNNING_STATES = frozenset({TaskState.TASK_STATE_SUBMITTED, TaskState.TASK_STATE_WORKING})


async def whole_sections(events: AsyncIterator[Any]) -> AsyncIterator[Any]:
    """``events`` with each section of ``aion:stream-delta`` joined into one chunk.

    The chunks of a section are held until its last one, and then go out as
    one chunk that starts the artifact over and carries the section's whole
    text, its routing target and the ``lastChunk`` its last chunk had. An
    end mark adds nothing to the text and only ends the section. Every other
    event goes out as it comes.

    A section still open when the turn reaches its outcome - a status
    update in a state other than submitted or working, or a Task - goes out
    before it, as it does when the events end or break off: the task keeps
    what was streamed, as it would have chunk by chunk.

    Closing the returned stream closes ``events``.
    """
    held: list[TaskArtifactUpdateEvent] = []
    try:
        async for event in events:
            if _is_section_chunk(event):
                if not event.append and held:
                    yield _joined(held)
                    held = []
                if not held and event.append and event.last_chunk and not _has_text(event):
                    # The end mark of a section that has gone out already.
                    continue
                held.append(event)
                if event.last_chunk:
                    yield _joined(held)
                    held = []
                continue
            if held and _reaches_outcome(event):
                yield _joined(held)
                held = []
            yield event
    except Exception:
        if held:
            yield _joined(held)
        raise
    else:
        if held:
            yield _joined(held)
    finally:
        aclose = getattr(events, "aclose", None)
        if aclose is not None:
            await aclose()


def _is_section_chunk(event: Any) -> bool:
    return (
        isinstance(event, TaskArtifactUpdateEvent)
        and event.artifact.artifact_id == ArtifactId.STREAM_DELTA.value
    )


def _reaches_outcome(event: Any) -> bool:
    if isinstance(event, Task):
        return True
    return isinstance(event, TaskStatusUpdateEvent) and event.status.state not in _RUNNING_STATES


def _has_text(event: TaskArtifactUpdateEvent) -> bool:
    return any(part.WhichOneof("content") == "text" and part.text for part in event.artifact.parts)


def _joined(chunks: list[TaskArtifactUpdateEvent]) -> TaskArtifactUpdateEvent:
    """One chunk with the parts of ``chunks``, their text joined, that starts the artifact over."""
    joined = TaskArtifactUpdateEvent()
    joined.CopyFrom(chunks[0])
    for chunk in chunks[1:]:
        joined.artifact.parts.extend(chunk.artifact.parts)
    join_stream_delta(joined.artifact)
    joined.append = False
    joined.last_chunk = chunks[-1].last_chunk
    return joined
