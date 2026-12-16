"""The spans a request to the agent's server opens, and the span each log line names.

Every HTTP request runs in ``REQUEST_SPAN_NAME`` (``TracingMiddleware``),
which continues the platform's trace when the request carries one. a2a-sdk's
``OpenTelemetryPlugin`` opens the span of the A2A method inside it, and an
agent turn runs in ``TURN_SPAN_NAME`` inside that. A log line names the span
it was written in (``AionLogFilter``), so these names are what the logs show.

Spans other instrumentation opens around them - FastAPI opens its own from
0.16x on - are not pinned here.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Iterable

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from aion.core.constants.a2a import TRACEABILITY_EXTENSION_URI_V1
from aion.server.agent.execution.request_executor import TURN_SPAN_NAME
from aion.server.constants import HEALTH_CHECK_URL
from aion.server.core.middlewares.tracing import REQUEST_SPAN_NAME
from aion.server.opentelemetry import get_span_info
from aion.server.opentelemetry.tracing import TRACER_NAME
from tests.support.agent_app import agent_app

PLATFORM_TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
PLATFORM_SPAN_ID = "00f067aa0ba902b7"


@pytest.fixture
def spans(monkeypatch):
    """Every span the server finishes, through a provider of the test's own."""
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    yield exporter
    provider.shutdown()


class SpanNames(logging.Handler):
    """For each log line, its logger and the name of the span it was written in."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[tuple[str, str | None]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append((record.name, get_span_info().span_name))

    def spans_of(self, logger: str) -> set[str | None]:
        return {span for name, span in self.lines if name == logger}


@pytest.fixture
def log_spans():
    handler = SpanNames()
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    yield handler
    root.removeHandler(handler)
    root.setLevel(level)


def traced_message(text: str, **configuration: Any) -> dict[str, Any]:
    """``SendMessage`` params with one text part, carrying the platform's trace."""
    params: dict[str, Any] = {
        "message": {
            "messageId": uuid.uuid4().hex,
            "contextId": str(uuid.uuid4()),
            "role": "ROLE_USER",
            "parts": [{"text": text}],
        },
        "metadata": {
            TRACEABILITY_EXTENSION_URI_V1: {
                "version": "1.0.0",
                "traceparent": f"00-{PLATFORM_TRACE_ID}-{PLATFORM_SPAN_ID}-01",
            },
        },
    }
    if configuration:
        params["configuration"] = configuration
    return params


async def finished(exporter: InMemorySpanExporter, names: Iterable[str]) -> dict[str, ReadableSpan]:
    """The finished spans by name, once every one of ``names`` has finished.

    A turn's span ends when the executor returns, which can come just after
    the answer has left.
    """
    wanted = set(names)
    for _ in range(200):
        spans = {span.name: span for span in exporter.get_finished_spans()}
        if wanted <= spans.keys():
            return spans
        await asyncio.sleep(0.01)
    raise AssertionError(f"spans not finished: {sorted(wanted - spans.keys())}")


@pytest.mark.asyncio
async def test_a_message_runs_in_the_request_the_method_and_the_turn_spans(spans) -> None:
    async with agent_app() as served:
        spans.clear()
        answer = await served.rpc("SendMessage", traced_message("hello"))
        named = await finished(spans, [REQUEST_SPAN_NAME, "SendMessage", TURN_SPAN_NAME])
        platform_trace = [
            span for span in spans.get_finished_spans() if span.context.trace_id == int(PLATFORM_TRACE_ID, 16)
        ]

    task = answer["result"]["task"]
    request, method, turn = named[REQUEST_SPAN_NAME], named["SendMessage"], named[TURN_SPAN_NAME]
    assert sorted(span.name for span in platform_trace) == sorted([REQUEST_SPAN_NAME, "SendMessage", TURN_SPAN_NAME])
    assert format(request.parent.span_id, "016x") == PLATFORM_SPAN_ID
    assert method.parent.span_id == request.context.span_id
    assert turn.parent.span_id == method.context.span_id
    assert (request.kind, method.kind, turn.kind) == (SpanKind.SERVER, SpanKind.SERVER, SpanKind.INTERNAL)
    assert request.status.status_code == StatusCode.OK
    assert turn.status.status_code == StatusCode.OK
    assert method.attributes["a2a.task.id"] == task["id"]
    assert turn.attributes["a2a.task.id"] == task["id"]
    assert turn.attributes["gen_ai.conversation.id"] == task["contextId"]


@pytest.mark.asyncio
async def test_a_streamed_turn_runs_inside_the_streaming_method_span(spans, monkeypatch) -> None:
    # sse-starlette before 2 keeps one exit event for the process, bound to
    # the event loop of the first stream; each test here has a loop of its own.
    from sse_starlette.sse import AppStatus

    monkeypatch.setattr(AppStatus, "should_exit_event", None, raising=False)
    async with agent_app() as served:
        spans.clear()
        events = await served.rpc("SendStreamingMessage", traced_message("hello"))
        named = await finished(spans, [REQUEST_SPAN_NAME, "SendStreamingMessage", TURN_SPAN_NAME])

    assert events[-1]["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
    request, method, turn = named[REQUEST_SPAN_NAME], named["SendStreamingMessage"], named[TURN_SPAN_NAME]
    assert method.parent.span_id == request.context.span_id
    assert turn.parent.span_id == method.context.span_id
    assert turn.context.trace_id == int(PLATFORM_TRACE_ID, 16)


@pytest.mark.asyncio
async def test_a_cancelled_turn_is_not_an_error(spans) -> None:
    async with agent_app() as served:
        spans.clear()
        answer = await served.rpc("SendMessage", traced_message("hold", returnImmediately=True))
        task_id = answer["result"]["task"]["id"]
        cancelled = await served.rpc("CancelTask", {"id": task_id})
        served.release.set()
        named = await finished(spans, [TURN_SPAN_NAME])

    assert cancelled["result"]["status"]["state"] == "TASK_STATE_CANCELED"
    assert named[TURN_SPAN_NAME].status.status_code != StatusCode.ERROR


@pytest.mark.asyncio
async def test_a_health_probe_runs_in_the_request_span_alone(spans) -> None:
    async with agent_app() as served:
        spans.clear()
        response = await served.client.get(HEALTH_CHECK_URL)
        every = spans.get_finished_spans()

    assert response.status_code == 200
    # Aion's own spans and a2a-sdk's: no A2A method span, no turn.
    assert [span.name for span in every if span.instrumentation_scope.name.startswith((TRACER_NAME, "a2a"))] == [
        REQUEST_SPAN_NAME
    ]


@pytest.mark.asyncio
async def test_log_lines_name_the_span_they_were_written_in(spans, log_spans) -> None:
    async with agent_app() as served:
        spans.clear()
        log_spans.lines.clear()
        await served.rpc("SendMessage", traced_message("hello"))
        await finished(spans, [TURN_SPAN_NAME])

    assert log_spans.spans_of("aion.server.core.middlewares.tracing") == {REQUEST_SPAN_NAME}
    assert log_spans.spans_of("aion.langgraph.server.execution.langgraph_executor") == {TURN_SPAN_NAME}


@pytest.mark.parametrize("flags", ["00", "01"])
async def test_a_turn_continues_the_platform_trace_on_model_and_mcp_requests(spans, monkeypatch, flags):
    """Observe both HTTP transports with an actual traced SendMessage running a graph."""
    import httpx
    from langgraph.graph import MessagesState, StateGraph, START, END
    from langchain_core.messages import AIMessage

    from aion.api.model_service_client import AionModelClientConfig
    from aion.mcp.endpoints import aion_mcp_http_client
    from tests.support import agent_app as app_module

    observed = {}

    async def handle(_, request):
        observed[request.url.path] = (request.headers.get("traceparent"), request.headers.get("tracestate"))
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    model = AionModelClientConfig("https://api.test/v1", "token")

    async def answer(state):
        observed["turn"] = trace.get_current_span().get_span_context().span_id
        async with model.async_openai_kwargs()["http_client"] as client:
            await client.post("https://api.test/v1/chat/completions")
        async with aion_mcp_http_client(headers={"Authorization": "Bearer test"}) as client:
            await client.post("https://api.test/mcp/capabilities/mcp.aion.docs")
        return {"messages": [AIMessage(content="done")]}

    def graph(release):
        builder = StateGraph(MessagesState)
        builder.add_node("answer", answer)
        builder.add_edge(START, "answer")
        builder.add_edge("answer", END)
        return builder

    monkeypatch.setattr(app_module, "_graph", graph)
    async with agent_app() as served:
        spans.clear()
        params = traced_message("hello")
        params["metadata"][TRACEABILITY_EXTENSION_URI_V1].update(
            traceparent=f"00-{PLATFORM_TRACE_ID}-{PLATFORM_SPAN_ID}-{flags}",
            tracestate=[{"key": "one", "value": "first"}, {"key": "two", "value": "second"}],
        )
        result = await served.rpc("SendMessage", params)
    assert result["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
    # Unsampled spans still have valid IDs but do not reach the exporter.
    turn = observed.pop("turn")
    assert turn and turn != int(PLATFORM_SPAN_ID, 16)
    expected = (f"00-{PLATFORM_TRACE_ID}-{turn:016x}-{flags}", "one=first,two=second")
    assert observed == {"/v1/chat/completions": expected, "/mcp/capabilities/mcp.aion.docs": expected}
