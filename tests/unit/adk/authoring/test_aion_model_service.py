"""Exercise AionLiteLlm through ADK, LiteLLM and the OpenAI HTTP transport."""

from __future__ import annotations

from unittest.mock import AsyncMock
import json

import httpx
import litellm
import openai
import pytest
from google.adk.models.llm_request import LlmRequest
from google.genai import types

from aion.adk.authoring import models
from aion.adk.authoring.models import aion_lite_llm
from tests.unit.support.model_service import REFUSED, AionModelService, text, tool_call

QUESTION = "Look at these."
OPENAI_ANSWER = '{"error":{"message":"Invalid file data","type":"invalid_request_error","code":"invalid_value"}}'
REFUSALS = {
    "an OpenAI model": (
        "OpenRouter API request failed: 400 Bad Request - "
        + json.dumps({"error": {"message": "Provider returned error", "code": 400, "metadata": {"raw": OPENAI_ANSWER}}})
    ),
    "another provider": (
        'OpenRouter API request failed: 400 Bad Request - {"error":{"message":"Provider returned error","code":400}}'
    ),
}
"""A provider's refusal as the service words it; LiteLLM reads a refusal from the first by its words alone."""


class _Config:
    def litellm_kwargs(self):
        return {"api_base": "https://models.test/v1", "api_key": "placeholder"}


def _serve(monkeypatch, service: AionModelService) -> AionModelService:
    send = litellm.acompletion

    async def acompletion(**kwargs):
        client = openai.AsyncOpenAI(
            api_key="key", base_url="https://models.test/v1", max_retries=0,
            http_client=httpx.AsyncClient(transport=service.transport),
        )
        return await send(**kwargs, client=client)

    async def acreate_file(**kwargs):
        raise AssertionError("a document was uploaded to the provider's Files API")

    monkeypatch.setattr(litellm, "acompletion", acompletion)
    monkeypatch.setattr(litellm, "acreate_file", acreate_file)
    monkeypatch.setattr(models, "aion_openai_config", lambda: _Config())
    monkeypatch.setattr(models, "aion_model_api_key", lambda: "jwt")
    monkeypatch.setattr(models, "aion_jwt_api_key", AsyncMock(return_value="jwt"))
    monkeypatch.setattr(models, "aion_model_request_headers", lambda headers=None: {})
    return service


def _inline(content: bytes, mime_type: str, name: str) -> types.Part:
    return types.Part(inline_data=types.Blob(data=content, mime_type=mime_type, display_name=name))


def _request(*parts: types.Part) -> LlmRequest:
    return LlmRequest(model="openai/gpt-test", contents=[types.Content(role="user", parts=[types.Part(text=QUESTION), *parts])])


async def _ask_streamed(*parts: types.Part) -> str:
    """The streamed answer to a question with ``parts``, as ADK's runner asks for it."""
    responses = [
        response async for response in aion_lite_llm("openai/gpt-test").generate_content_async(_request(*parts), stream=True)
    ]
    return "".join(part.text or "" for response in responses if response.partial for part in response.content.parts)


REPORT = _inline(b"%PDF-1.7 report", "application/pdf", "report.pdf")
DATA = _inline(b"\x00data", REFUSED, "data.bin")


class TestARequestWithoutAStream:
    """The request is streamed and answered with the response its chunks make."""

    async def test_the_model_answers_once(self, monkeypatch) -> None:
        service = _serve(monkeypatch, AionModelService())

        responses = [
            response async for response in aion_lite_llm("openai/gpt-test").generate_content_async(_request(), stream=False)
        ]

        assert [response.content.parts[0].text for response in responses] == ["ok"]
        assert [request["stream"] for request in service.requests] == [True]

    async def test_an_agent_behind_an_agent_tool(self, monkeypatch) -> None:
        """ADK runs the agent of an ``AgentTool`` without a stream, whatever the caller's run asks for."""
        from google.adk.agents import LlmAgent
        from google.adk.agents.run_config import RunConfig, StreamingMode
        from google.adk.runners import Runner
        from google.adk.sessions import InMemorySessionService
        from google.adk.tools.agent_tool import AgentTool

        service = _serve(monkeypatch, AionModelService(answers=[
            tool_call("helper", {"request": "What is 2+2?"}),
            text("4"),
            text("The helper says 4."),
        ]))
        helper = LlmAgent(name="helper", model=aion_lite_llm("openai/gpt-test"), instruction="Answer the question.")
        root = LlmAgent(
            name="root", model=aion_lite_llm("openai/gpt-test"), instruction="Ask the helper.", tools=[AgentTool(agent=helper)],
        )
        runner = Runner(app_name="app", agent=root, session_service=InMemorySessionService())
        session = await runner.session_service.create_session(app_name="app", user_id="user")

        answers = [
            part.text
            async for event in runner.run_async(
                user_id="user", session_id=session.id,
                new_message=types.Content(role="user", parts=[types.Part(text="Ask the helper what 2+2 is.")]),
                run_config=RunConfig(streaming_mode=StreamingMode.SSE),
            )
            if event.author == "root" and not event.partial and event.content
            for part in event.content.parts
            if part.text
        ]

        assert answers == ["The helper says 4."]
        assert [request["stream"] for request in service.requests] == [True, True, True]


class TestARefusalInTheStream:
    """A provider's refusal arrives as the stream's error event, with no HTTP status."""

    @pytest.mark.parametrize("refusal", REFUSALS.values(), ids=REFUSALS.keys())
    @pytest.mark.parametrize("stream", [False, True])
    async def test_the_full_request_is_refused_once_per_invocation(self, monkeypatch, refusal, stream):
        service = _serve(monkeypatch, AionModelService(refusal=refusal, refuse_audio=True))
        model = aion_lite_llm("openai/gpt-test")
        request = _request(REPORT, _inline(b"clip", "audio/wav", "clip.wav"))
        original = request.model_dump()
        for _ in range(2):
            with pytest.raises(openai.APIError):
                [reply async for reply in model.generate_content_async(request, stream=stream)]
        assert service.described(QUESTION) == [["report.pdf"]] * 2
        assert all(req["content"][-1]["input_audio"]["data"] == "Y2xpcA==" for req in service.requests)
        assert request.model_dump() == original

    async def test_a_provider_failure_that_is_not_a_refusal_is_raised_after_one_request(self, monkeypatch) -> None:
        failure = {"message": "OpenRouter API request failed: 429 Too Many Requests - {}", "type": "api_error", "param": None,
                   "code": None}
        service = _serve(monkeypatch, AionModelService(failure=failure))

        with pytest.raises(openai.APIError) as raised:
            await _ask_streamed(REPORT, DATA)

        assert raised.value.status_code == 429
        assert len(service.requests) == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("mime", "fmt"), [("audio/mpeg", "mp3"), ("audio/x-wav", "wav")])
async def test_recording_on_the_adk_wire(monkeypatch, stream, mime, fmt):
    service = _serve(monkeypatch, AionModelService())
    responses = [reply async for reply in aion_lite_llm("openai/gpt-test").generate_content_async(
        _request(_inline(b"clip", mime, "clip")), stream=stream)]
    assert responses and service.requests[0]["content"][-1] == {
        "type": "input_audio", "input_audio": {"format": fmt, "data": "Y2xpcA=="}}


async def test_mixed_case_adk_audio_url_reaches_chat_with_its_original_bytes(monkeypatch):
    service = _serve(monkeypatch, AionModelService())
    model = aion_lite_llm("openai/gpt-test")
    url = "data:AUDIO/X-WAV;BASE64,Y2xpcA=="
    messages = [{"role": "user", "content": [{"type": "audio_url", "audio_url": {"url": url}}]}]

    await model.llm_client.acompletion(model="openai/gpt-test", messages=messages)

    assert [request["content"] for request in service.requests] == [
        [{"type": "input_audio", "input_audio": {"format": "wav", "data": "Y2xpcA=="}}]
    ]
    assert messages[0]["content"][0]["audio_url"]["url"] == url


async def test_audio_from_an_adk_tool_on_the_wire(monkeypatch):
    from importlib.metadata import version
    from packaging.version import Version
    if Version(version("google-adk")) < Version("2.7"):
        pytest.skip("LiteLlm forwards function response media from ADK 2.7")
    service = _serve(monkeypatch, AionModelService())
    media = types.FunctionResponsePart(inline_data=types.FunctionResponseBlob(data=b"clip", mime_type="audio/mpeg"))
    part = types.Part(function_response=types.FunctionResponse(name="record", id="call", response={"ok": True},
                                                             parts=[media]))
    request = LlmRequest(model="openai/gpt-test", contents=[types.Content(role="user", parts=[part])])
    responses = [reply async for reply in aion_lite_llm("openai/gpt-test").generate_content_async(request)]
    assert responses and {"type": "input_audio", "input_audio": {"format": "mp3", "data": "Y2xpcA=="}} in service.requests[0]["content"]
