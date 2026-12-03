"""A stored file reaches the model by its content, and the framework's state by its address.

On a deployment that stores files, the bytes a caller sends are uploaded
before the agent runs, and the task and the agent hold an address. A model
is sent the content all the same: the SDK reads the file for the request -
in the turn the request starts, from what the request stored. The storage
here is the stub backend, which keeps its files in the server's memory under
addresses that lead nowhere - the content can only have come from the server
itself, in the request's turn and in later ones.

A file the agent's model answers with is stored once: the client gets its
address, and the framework's own state - a LangGraph checkpoint, an ADK
session - keeps the same address, not the bytes. So is an image an ADK tool
returns, which never reaches the client: the session keeps its address, and
the model is sent its content, in the same turn and in later ones.
"""

from __future__ import annotations

import json

import pytest
import pytest_asyncio

from tests.scenarios.conftest import serve_for
from tests.scenarios.frameworks import FILE_INLINING_AGENTS, Framework
from tests.scenarios.harness import (
    DISTRIBUTION_EXTENSION_URI,
    FileAttachment,
    ScenarioClient,
    ServeVariant,
    distribution_metadata,
    final_task,
    section_texts,
)
from tests.scenarios.agents.native_script import ATTACHED, SNAPSHOT
from tests.scenarios.harness.recorder import stored_messages

pytestmark = [pytest.mark.native, pytest.mark.files]

STUB_URL_PREFIX = "https://stub-storage.example.com/files/"

FILE_STORAGE = ServeVariant(
    name="file-storage",
    enabled_extensions=(DISTRIBUTION_EXTENSION_URI,),
    env={"FILE_STORAGE_BACKEND": "stub"},
)

PNG = FileAttachment(name="pixel.png", media_type="image/png", content=b"\x89PNG\r\n\x1a\n" + b"\0" * 16)
PDF = FileAttachment(name="report.pdf", media_type="application/pdf", content=b"%PDF-1.7\n" + b"report " * 8)


@pytest_asyncio.fixture(loop_scope="session")
async def storing(framework: Framework):
    """A client on the file-inlining agent of a deployment that stores files."""
    server = serve_for(FILE_INLINING_AGENTS[framework.name], FILE_STORAGE)
    async with await ScenarioClient.connect(server.base_url, server.variant.agent_id) as client:
        yield client


async def _send(client: ScenarioClient, text: str, files=(), **kwargs):
    return await client.send(
        text,
        files=list(files),
        metadata=distribution_metadata(),
        extensions=[DISTRIBUTION_EXTENSION_URI],
        **kwargs,
    )


def _files_the_model_received(events) -> list[dict]:
    (answer,) = section_texts(events)
    return [part for part in json.loads(answer) if part["type"] == "file"]


async def test_the_model_receives_the_bytes_of_a_file_the_server_stored(storing: ScenarioClient) -> None:
    """An image and a document, each with every byte and no address left in the request."""
    events = await _send(storing, "inputs", files=[PNG, PDF])

    assert final_task(events).state == "COMPLETED"
    assert _files_the_model_received(events) == [
        {"type": "file", "mime_type": PNG.media_type, "size": len(PNG.content)},
        {"type": "file", "mime_type": PDF.media_type, "size": len(PDF.content)},
    ]


async def test_the_task_still_holds_the_address_and_no_bytes(storing: ScenarioClient) -> None:
    """Content goes into the model request only: what is stored is the address."""
    events = await _send(storing, "inputs", files=[PDF])

    stored = await storing.get_task(final_task(events).task_id)

    file_parts = [
        part for message in stored_messages(stored) for part in message.parts if part.WhichOneof("content") != "text"
    ]
    assert [part.WhichOneof("content") for part in file_parts] == ["url"]
    assert file_parts[0].url.startswith(STUB_URL_PREFIX)


async def test_a_file_the_model_answers_with_is_kept_in_the_state_as_the_address_the_client_got(
    storing: ScenarioClient, framework: Framework,
) -> None:
    """One upload: the state holds the address the task holds, and no bytes."""
    events = await _send(storing, "attach")
    answered = final_task(events)
    assert answered.state == "COMPLETED"

    stored = await storing.get_task(answered.task_id)
    sent = [
        part
        for parts in [message.parts for message in stored_messages(stored)] + [artifact.parts for artifact in stored.artifacts]
        for part in parts
        if part.WhichOneof("content") in ("url", "raw")
    ]
    expected_refs = 2 if framework.commits_streamed_reply else 1
    assert [part.WhichOneof("content") for part in sent] == ["url"] * expected_refs
    assert len({part.url for part in sent}) == 1
    if framework.commits_streamed_reply:
        assert sum(part.HasField("url") for msg in stored.history for part in msg.parts) == 1
    assert sent[0].url.startswith(STUB_URL_PREFIX)
    assert ATTACHED in " ".join(section_texts(events))

    described = await _send(storing, "state-files", context_id=answered.context_id)

    (answer,) = section_texts(described)
    assert json.loads(answer) == [{"url": sent[0].url, "inline": False}]


@pytest.mark.capability("tool-media")
async def test_a_tools_image_is_kept_as_a_link_and_reaches_the_model_as_its_content(
    storing: ScenarioClient,
) -> None:
    media_type, content = SNAPSHOT
    sent_to_the_model = [{"mime_type": media_type, "size": len(content)}]

    events = await _send(storing, "snapshot")
    answered = final_task(events)
    assert answered.state == "COMPLETED"
    (answer,) = section_texts(events)
    assert json.loads(answer) == sent_to_the_model, "the model sees the image in the turn the tool ran"

    described = await _send(storing, "state-files", context_id=answered.context_id)
    (kept,) = json.loads(section_texts(described)[0])
    assert kept["inline"] is False and kept["url"].startswith(STUB_URL_PREFIX)

    later = await _send(storing, "tool-media", context_id=answered.context_id)
    assert json.loads(section_texts(later)[0]) == sent_to_the_model, "a later turn sends the model the content again"
