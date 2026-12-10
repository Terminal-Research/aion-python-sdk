"""File preparation and refusal boundaries for a LangGraph node."""

import asyncio
import base64

import openai
import pytest
from langchain_core.messages.content import create_file_block, create_image_block, create_video_block

from aion.core.agent.testing import InMemoryConversation, use_conversation
from aion.core.exceptions import ModelFileTooLargeError
from aion.core.settings import file_settings
from aion.langgraph.authoring import inline_files, inline_files_sync
from tests.unit.langgraph.authoring.test_aion_model_service import _model, _question
from tests.unit.support.model_service import AionModelService, text

PDF, PNG = b"pdf", b"png"


@pytest.mark.parametrize("method", ["inline", "inline_sync", "invoke", "ainvoke", "stream", "astream"])
async def test_unreadable_recording_never_reaches_the_model(method, monkeypatch):
    monkeypatch.setattr(file_settings, "model_file_max_bytes", 2)
    url = "https://files.test/clip"
    messages = _question({"type": "audio", "url": url, "mime_type": "audio/wav"})
    service = AionModelService()
    model = _model(service)
    with use_conversation(InMemoryConversation(files={url: b"clip"})), pytest.raises(ModelFileTooLargeError):
        if method == "inline":
            await inline_files(messages)
        elif method == "inline_sync":
            await asyncio.to_thread(inline_files_sync, messages)
        elif method == "invoke":
            await asyncio.to_thread(model.invoke, messages)
        elif method == "stream":
            await asyncio.to_thread(lambda: list(model.stream(messages)))
        elif method == "ainvoke":
            await model.ainvoke(messages)
        else:
            [chunk async for chunk in model.astream(messages)]
    assert service.requests == []
    assert messages[0].content[-1]["url"] == url


async def test_framework_conversion_failure_precedes_http():
    service = AionModelService()
    video = create_video_block(base64="Y2xpcA==", mime_type="video/mp4")
    with pytest.raises(ValueError):
        await _model(service).ainvoke(_question(video))
    assert service.requests == []


async def test_failure_after_first_chunk_reaches_the_node_once():
    service = AionModelService(answers=[[text("hello")[0], {"error": {"message": "broken stream"}}]])
    stream = _model(service).astream(_question({"type": "input_audio", "input_audio": {"format": "wav", "data": "YQ=="}}))
    assert (await anext(stream)).content == "he"
    with pytest.raises(openai.APIError, match="broken stream"):
        [chunk async for chunk in stream]
    assert len(service.requests) == 1


class TestReading:
    """How the files of a request are read."""

    URL = "https://files.test/report?grant=abc"

    class _Recording(InMemoryConversation):
        def __init__(self, files: dict[str, bytes], *, together: int = 0) -> None:
            super().__init__(files=files)
            self.reads: list[str] = []
            self._together = together
            self._started = asyncio.Event()

        async def read_file(self, part, *, max_bytes=None):
            self.reads.append(part.url)
            if self._together and len(self.reads) >= self._together:
                self._started.set()
            if self._together:
                await asyncio.wait_for(self._started.wait(), timeout=2)
            return await super().read_file(part, max_bytes=max_bytes)

    async def test_the_files_of_a_request_are_read_at_once(self) -> None:
        """Each read here waits until the other has started: one after another, they would wait forever."""
        conversation = self._Recording({"https://files.test/a": PDF, "https://files.test/b": PNG}, together=2)
        question = _question(
            create_file_block(url="https://files.test/a", mime_type="application/pdf", filename="a.pdf"),
            create_image_block(url="https://files.test/b", mime_type="image/png", filename="b.png"),
        )

        with use_conversation(conversation):
            [message] = await inline_files(question)

        assert base64.b64decode(message.content[1]["base64"]) == PDF
        assert base64.b64decode(message.content[2]["base64"]) == PNG
