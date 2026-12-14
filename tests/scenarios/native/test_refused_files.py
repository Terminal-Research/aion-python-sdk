"""A provider refusal fails the task and retains the original attachments."""

from __future__ import annotations

import pytest
import pytest_asyncio

from tests.scenarios.agents.native_script import REFUSED_MEDIA_TYPE
from tests.scenarios.conftest import serve_for
from tests.scenarios.frameworks import REFUSED_FILES_AGENTS, Framework
from tests.scenarios.harness import (
    DISTRIBUTION_EXTENSION_URI,
    FileAttachment,
    ScenarioClient,
    ServeVariant,
    distribution_metadata,
    final_task,
    section_texts,
)
from tests.scenarios.harness.recorder import stored_messages

pytestmark = [pytest.mark.native, pytest.mark.files]

FILE_STORAGE = ServeVariant(
    name="file-storage",
    enabled_extensions=(DISTRIBUTION_EXTENSION_URI,),
    env={"FILE_STORAGE_BACKEND": "stub"},
)

PNG = FileAttachment(name="pixel.png", media_type="image/png", content=b"\x89PNG\r\n\x1a\n" + b"\0" * 16)
CLIP = FileAttachment(name="clip.video", media_type=REFUSED_MEDIA_TYPE, content=b"clip " * 8)


@pytest_asyncio.fixture(loop_scope="session")
async def client(framework: Framework):
    """A client on the refused-files agent of a deployment that stores files."""
    server = serve_for(REFUSED_FILES_AGENTS[framework.name], FILE_STORAGE)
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


async def test_a_refused_attachment_fails_the_task(client: ScenarioClient) -> None:
    """A multimodal request that the provider refuses fails at the caller."""
    events = await _send(client, "inputs", files=[PNG, CLIP])
    assert final_task(events).state == "FAILED"
    assert section_texts(events) == []


async def test_the_task_keeps_the_file_as_it_was_sent(client: ScenarioClient) -> None:
    """The failed task retains the original file address in its message."""
    events = await _send(client, "say hello", files=[CLIP])

    stored = await client.get_task(final_task(events).task_id)

    files = [
        part for message in stored_messages(stored) for part in message.parts if part.WhichOneof("content") != "text"
    ]
    assert [(part.WhichOneof("content"), part.media_type) for part in files] == [("url", CLIP.media_type)]
    assert final_task(events).state == "FAILED"
