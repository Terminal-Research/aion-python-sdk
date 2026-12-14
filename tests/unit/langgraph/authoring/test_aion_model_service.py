"""Exercise the SDK chat model through the real client and an SSE transport."""

from __future__ import annotations

import base64
import json

import httpx
import openai
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.messages.content import create_file_block, create_text_block
from langchain_core.tools import tool
from langgraph.graph import END, START, MessagesState, StateGraph
from pydantic import BaseModel

from aion.langgraph.authoring.models import _file_inlining_chat_openai
from tests.unit.support.model_service import REFUSED, AionModelService, text, tool_call

QUESTION = "Look at these."


def _model(service: AionModelService, **kwargs):
    return _file_inlining_chat_openai()(
        model="gpt-test",
        api_key="key",
        base_url="https://models.test/v1",
        http_client=httpx.Client(transport=service.transport),
        http_async_client=httpx.AsyncClient(transport=service.transport),
        max_retries=0,
        **kwargs,
    )


def _file(content: bytes, mime_type: str, name: str) -> dict:
    return create_file_block(base64=base64.b64encode(content).decode(), mime_type=mime_type, filename=name)


def _question(*files: dict) -> list[HumanMessage]:
    return [HumanMessage(content=[create_text_block(text=QUESTION), *files])]


def _graph(node) -> object:
    builder = StateGraph(MessagesState)
    builder.add_node("answer", node)
    builder.add_edge(START, "answer")
    builder.add_edge("answer", END)
    return builder.compile()


REPORT = _file(b"%PDF-1.7 report", "application/pdf", "report.pdf")
DATA = _file(b"\x00data", REFUSED, "data.bin")


class TestACallWithoutAStream:
    """The call is answered from a streamed request: the service answers a request without one with a stream."""

    async def test_ainvoke_outside_a_graph(self) -> None:
        service = AionModelService()

        answer = await _model(service).ainvoke("What is 2+2?")

        assert isinstance(answer, AIMessage)
        assert answer.content == "ok"
        assert [request["stream"] for request in service.requests] == [True]

    def test_invoke_outside_a_graph(self) -> None:
        service = AionModelService()

        assert _model(service).invoke("What is 2+2?").content == "ok"
        assert [request["stream"] for request in service.requests] == [True]
        assert service.requests[0]["headers"].get_list("Accept") == ["text/event-stream"]

    async def test_a_graph_run_that_does_not_stream_its_messages(self) -> None:
        service = AionModelService()
        model = _model(service)

        async def answer(state):
            return {"messages": [await model.ainvoke(state["messages"])]}

        result = await _graph(answer).ainvoke({"messages": [HumanMessage("What is 2+2?")]})

        assert result["messages"][-1].content == "ok"
        assert [request["stream"] for request in service.requests] == [True]

    async def test_a_model_with_streaming_disabled(self) -> None:
        service = AionModelService()

        assert (await _model(service, disable_streaming=True).ainvoke("What is 2+2?")).content == "ok"
        assert [request["stream"] for request in service.requests] == [True]

    async def test_a_tool_call(self) -> None:
        @tool
        def add(a: int, b: int) -> int:
            """Add two numbers."""
            return a + b

        service = AionModelService(answers=[tool_call("add", {"a": 2, "b": 2})])

        answer = await _model(service).bind_tools([add]).ainvoke("What is 2+2?")

        assert [(call["name"], call["args"]) for call in answer.tool_calls] == [("add", {"a": 2, "b": 2})]

    async def test_structured_output_with_a_json_only_accept_header(self) -> None:
        class Answer(BaseModel):
            value: int

        service = AionModelService(answers=[text(json.dumps({"value": 4}))])

        model = _model(service, streaming=False, model_kwargs={"extra_headers": {"Accept": "application/json"}})

        assert await model.with_structured_output(Answer, method="json_schema").ainvoke("What is 2+2?") == Answer(value=4)
        request, = service.requests
        assert request["stream"] is True
        assert request["headers"].get_list("Accept") == ["text/event-stream"]
        assert request["headers"]["Content-Type"] == "application/json"


class TestARefusalInTheStream:
    @pytest.mark.parametrize("method", ["invoke", "ainvoke", "stream", "astream"])
    async def test_provider_refusal_reaches_the_node_with_the_full_request(self, method):
        service = AionModelService(refuse_audio=True)
        model = _model(service)
        messages = _question(REPORT, {"type": "input_audio", "input_audio": {"format": "wav", "data": "Y2xpcA=="}})
        for _ in range(2):
            with pytest.raises(openai.APIError, match="400"):
                call = getattr(model, method)(messages, extra_headers={"X-Request-ID": "test-id"})
                if method == "astream":
                    [chunk async for chunk in call]
                elif method == "ainvoke":
                    await call
                elif method == "stream":
                    list(call)
        assert service.described(QUESTION) == [["report.pdf"]] * 2
        assert all(req["content"][-1]["input_audio"]["data"] == "Y2xpcA==" for req in service.requests)
        assert all(req["headers"]["X-Request-ID"] == "test-id" for req in service.requests)

    @pytest.mark.parametrize(
        "failure",
        [
            {"message": "OpenRouter API request failed: 429 Too Many Requests - {}", "type": "api_error", "param": None,
             "code": None},
            {"message": "Model 'gpt-test' is not available for text chat completions.", "type": "invalid_request_error",
             "param": "model", "code": "model_not_supported"},
        ],
        ids=["a provider's rate limit", "the service's own error"],
    )
    async def test_a_failure_that_is_not_a_refusal_is_raised_after_one_request(self, failure: dict) -> None:
        service = AionModelService(failure=failure)

        with pytest.raises(openai.APIError):
            [chunk async for chunk in _model(service).astream(_question(REPORT, DATA))]

        assert len(service.requests) == 1
