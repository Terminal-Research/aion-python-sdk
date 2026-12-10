"""ADK surfaces a model or conversion error once, including after partial output."""

import pytest
from google.adk.models.llm_request import LlmRequest
from google.genai import types

from aion.adk.authoring.models import _file_inlining_lite_llm


@pytest.mark.parametrize("stream", [False, True])
async def test_tool_media_reaches_every_explicit_call(stream):
    error = ValueError("model refused audio")
    seen = []

    class Model:
        async def generate_content_async(self, request, stream=False):
            media = request.contents[0].parts[0].function_response.parts
            seen.append(media[0].inline_data.data)
            if stream:
                yield "partial"
            raise error

    media = types.FunctionResponsePart(inline_data=types.FunctionResponseBlob(data=b"clip", mime_type="audio/wav"))
    response = types.FunctionResponse(name="record", response={"ok": True}, parts=[media])
    request = LlmRequest(contents=[types.Content(role="user", parts=[types.Part(function_response=response)])])
    model = _file_inlining_lite_llm(Model)()
    for _ in range(2):
        replies = model.generate_content_async(request, stream=stream)
        if stream:
            assert await anext(replies) == "partial"
        with pytest.raises(ValueError) as caught:
            await anext(replies)
        assert caught.value is error
    assert seen == [b"clip", b"clip"]
