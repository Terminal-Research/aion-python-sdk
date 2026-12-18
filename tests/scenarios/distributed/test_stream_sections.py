"""A streamed answer: every chunk to the clients, each section once to the database.

The server running a task hands every chunk of ``aion:stream-delta`` to its
own subscribers as it comes, and writes the section once it ends: into the
task, and into the task's journal as one event with the section whole. A
subscriber on the other server follows the task from that journal, so it gets
the section in one event, starting the artifact over, when the section ends.
``GetTask`` reads the stored task: without the section while it is being
streamed, with all of it afterwards.

The owner writes nothing while a section runs, which is what a cancel made on
the other server must not depend on: the owner follows its task's journal,
which PostgreSQL announces the cancel's write to, and stops the turn almost at
once. A webhook of the task gets at most the chunk that was already on its way
after the cancelled task.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Optional, Sequence

import pytest
from a2a.types import Task, TaskState

from tests.scenarios.commands import STREAM_SLOW_INTERVAL_SECONDS, stream_text
from tests.scenarios.harness import STREAM_DELTA_ARTIFACT_ID as STREAM
from tests.scenarios.harness import CallbackServer, ScenarioClient
from tests.scenarios.harness.recorder import Ev, _payload_of, artifact_updates, stored_artifact, to_event

pytestmark = [pytest.mark.distributed]

CHUNKS = 20
"""Five seconds of streaming: time to read the task and subscribe while the section is open."""

CANCELLED_CHUNKS = 40
"""Ten seconds of streaming, far longer than a cancel takes to reach the owner."""

SUBSCRIBE_SECONDS = 30
"""How long the follower's subscription may take to end once the owner's stream has."""

CANCEL_REACHES_OWNER_SECONDS = 0.2
"""How soon after a cancel on the other server is answered the owner's stream closes.

Well below a chunk's interval (``STREAM_SLOW_INTERVAL_SECONDS``) and below
the 0.5 s a subscription polls the journal at when PostgreSQL's notifications
do not arrive: an owner that met it was woken by the cancel's write.
"""

PUSHES_SETTLE_SECONDS = 1.5
"""How long the webhook is watched after the owner's stream has closed: six chunks' worth."""


def _text_after(events: Sequence[Ev], start: str = "") -> str:
    """The stream-delta text a reader of ``events`` ends up with, from ``start``."""
    text = start
    for event in artifact_updates(events, STREAM):
        text = text + event.text if event.append else event.text
    return text


def _is_cancelled_task(body: dict) -> bool:
    return (body.get("task") or {}).get("status", {}).get("state") == "TASK_STATE_CANCELED"


def _stored_text(task: Task) -> Optional[str]:
    artifact = stored_artifact(task, STREAM)
    return None if artifact is None else "".join(part.text for part in artifact.parts)


async def _until_chunks(stream, events: list[Ev], count: int) -> str:
    """Read the owner's stream until ``count`` chunks with text have arrived; return the task id."""
    task_id: Optional[str] = None
    async for response in stream:
        event = to_event(_payload_of(response))
        events.append(event)
        task_id = task_id or event.task_id
        if len([update for update in artifact_updates(events, STREAM) if update.text]) >= count:
            break
    assert task_id is not None, f"the stream named no task: {events}"
    return task_id


@pytest.mark.command("stream-slow")
async def test_a_subscriber_on_the_other_server_gets_the_open_section_whole_when_it_ends(
    clients: tuple[ScenarioClient, ScenarioClient],
) -> None:
    first, second = clients
    owner: list[Ev] = []

    stream = first.stream(f"stream-slow {CHUNKS}")
    try:
        task_id = await _until_chunks(stream, owner, 3)
        during = await second.get_task(task_id)
        following = asyncio.create_task(second.subscribe(task_id))
        async for response in stream:
            owner.append(to_event(_payload_of(response)))
    finally:
        with contextlib.suppress(Exception):
            await stream.aclose()
    followed = await asyncio.wait_for(following, SUBSCRIBE_SECONDS)

    answer = stream_text(CHUNKS)
    assert len([update for update in artifact_updates(owner, STREAM) if update.text]) == CHUNKS, (
        f"the owner's client did not get every chunk: {owner}"
    )
    assert _text_after(owner) == answer
    assert _stored_text(during) is None, f"the section was stored while it was open: {during}"

    snapshot = followed[0]
    assert snapshot.kind == "task" and snapshot.state == "WORKING", f"no snapshot opened the stream: {followed}"
    sections = [update for update in artifact_updates(followed, STREAM) if update.text]
    assert len(sections) == 1, f"the follower did not get the section in one event: {followed}"
    assert sections[0].append is False and sections[0].text == answer
    assert _text_after(followed[1:], _stored_text(snapshot.raw) or "") == answer
    closing = followed[-1]
    assert closing.kind == "task" and closing.state == "COMPLETED", f"the follower's stream: {followed}"

    for client in (first, second):
        assert _stored_text(await client.get_task(task_id)) == answer


@pytest.mark.command("stream-slow")
async def test_a_cancel_on_the_other_server_stops_a_turn_in_the_middle_of_a_section(
    clients: tuple[ScenarioClient, ScenarioClient],
) -> None:
    """The owner's stream closes as CANCELED soon after the cancel, not when the section would end."""
    first, second = clients
    owner: list[Ev] = []
    streaming_seconds = CANCELLED_CHUNKS * STREAM_SLOW_INTERVAL_SECONDS

    stream = first.stream(f"stream-slow {CANCELLED_CHUNKS}")
    try:
        task_id = await _until_chunks(stream, owner, 2)
        answered = await second.cancel(task_id)
        assert answered.status.state == TaskState.TASK_STATE_CANCELED
        cancelled_at = asyncio.get_running_loop().time()
        async for response in stream:
            owner.append(to_event(_payload_of(response)))
        closed_after = asyncio.get_running_loop().time() - cancelled_at
    finally:
        with contextlib.suppress(Exception):
            await stream.aclose()

    closing = owner[-1]
    assert closing.kind == "task" and closing.state == "CANCELED", f"the owner's stream: {owner}"
    assert closed_after < streaming_seconds / 2, f"the owner's stream closed {closed_after:.1f}s after the cancel"
    for client in (first, second):
        assert (await client.get_task(task_id)).status.state == TaskState.TASK_STATE_CANCELED


@pytest.mark.command("stream-slow")
async def test_a_cancel_on_the_other_server_stops_the_turn_at_once_and_its_webhook_with_it(
    clients: tuple[ScenarioClient, ScenarioClient],
) -> None:
    """The owner's stream closes as CANCELED right after the cancel; the webhook gets no more than one chunk after it."""
    first, second = clients
    owner: list[Ev] = []
    loop = asyncio.get_running_loop()
    callback = await CallbackServer.start()
    try:
        stream = first.stream(f"stream-slow {CANCELLED_CHUNKS}", push_notification_url=callback.url)
        try:
            task_id = await _until_chunks(stream, owner, 2)
            answered = await second.cancel(task_id)
            assert answered.status.state == TaskState.TASK_STATE_CANCELED
            cancelled_at = loop.time()
            async for response in stream:
                owner.append(to_event(_payload_of(response)))
            closed_after = loop.time() - cancelled_at
        finally:
            with contextlib.suppress(Exception):
                await stream.aclose()
        await asyncio.sleep(PUSHES_SETTLE_SECONDS)
        pushed = [notification.body for notification in await callback.wait(timeout=0)]
    finally:
        await callback.stop()

    closing = owner[-1]
    assert closing.kind == "task" and closing.state == "CANCELED", f"the owner's stream: {owner}"
    assert closed_after < CANCEL_REACHES_OWNER_SECONDS, (
        f"the owner's stream closed {closed_after:.3f}s after the cancel was answered"
    )
    cancelled = next((index for index, body in enumerate(pushed) if _is_cancelled_task(body)), None)
    assert cancelled is not None, f"the webhook never got the cancelled task: {pushed}"
    chunks_after = [body for body in pushed[cancelled + 1 :] if "artifactUpdate" in body]
    assert len(chunks_after) <= 1, f"the webhook got {len(chunks_after)} chunks after the cancelled task: {pushed}"
