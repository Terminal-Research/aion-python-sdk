"""An OpenAI model on the Responses API, run through the executor as a deployment runs it.

A real ``ChatOpenAI(use_responses_api=True)`` reads a scripted server-sent
event stream in the Responses format from an ``httpx.MockTransport``, so what
reaches the converter is what ``langchain-openai`` makes of the wire, not a
hand-built chunk. No request leaves the process.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import Mock

from importlib.metadata import version

import httpx
import pytest
from a2a.types import Message, Part, Role, TaskArtifactUpdateEvent, TaskState, TaskStatusUpdateEvent
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from packaging.version import Version
from pydantic import BaseModel

from aion.core.a2a import ArtifactId
from aion.core.exceptions import TaskFailedError
from aion.langgraph.server.execution.langgraph_executor import LangGraphExecutor
from aion.server.agent.execution.request_executor import public_reason_of
from aion.server.agent.execution.scope import init_execution_scope
from tests.unit.langgraph.server.helpers import make_execution_config, make_mock_request_context

langchain_openai = pytest.importorskip("langchain_openai")

REFUSAL = "I can't help with that."

_REFUSAL_BLOCK_UNREAD = (
    AIMessage(content=[{"type": "refusal", "refusal": REFUSAL}]).content_blocks[0]["type"] == "refusal"
    and Version(version("langchain-openai")) < Version("1.7.4")
)
"""langchain-core gives a refusal as a block of its own, which langchain-openai reads only from 1.7.4."""
_RESPONSE = {
    "id": "resp_1", "object": "response", "created_at": 1, "model": "gpt-x", "status": "in_progress",
    "output": [], "parallel_tool_calls": True, "tool_choice": "auto", "tools": [], "usage": None,
}
_USAGE = {
    "input_tokens": 1, "output_tokens": 3, "total_tokens": 4,
    "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0},
}


def _event(kind: str, **fields: Any) -> dict:
    return {"type": kind, "sequence_number": 0, **fields}


def _responses_stream(pieces: list[str] | None) -> list[dict]:
    """The events of one Responses API answer: text streamed in ``pieces``, or a refusal when None."""
    at = {"item_id": "msg_1", "output_index": 0, "content_index": 0}
    events = [
        _event("response.created", response=_RESPONSE),
        _event("response.output_item.added", output_index=0,
               item={"id": "msg_1", "type": "message", "role": "assistant", "status": "in_progress", "content": []}),
    ]
    if pieces is not None:
        text = "".join(pieces)
        content = {"type": "output_text", "text": text, "annotations": []}
        events.append(_event("response.content_part.added", **at, part={**content, "text": ""}))
        events += [_event("response.output_text.delta", **at, delta=piece, logprobs=[]) for piece in pieces]
        events.append(_event("response.output_text.done", **at, text=text, logprobs=[]))
    else:
        content = {"type": "refusal", "refusal": REFUSAL}
        events.append(_event("response.content_part.added", **at, part={"type": "refusal", "refusal": ""}))
        events.append(_event("response.refusal.delta", **at, delta=REFUSAL))
        events.append(_event("response.refusal.done", **at, refusal=REFUSAL))
    item = {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed", "content": [content]}
    events.append(_event("response.content_part.done", **at, part=content))
    events.append(_event("response.output_item.done", output_index=0, item=item))
    events.append(_event("response.completed", response={**_RESPONSE, "status": "completed", "output": [item],
                                                         "usage": _USAGE}))
    return events


def _chat_completions_refusal() -> dict:
    return {
        "id": "c1", "object": "chat.completion", "created": 1, "model": "gpt-x",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": None, "refusal": REFUSAL}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 3, "total_tokens": 4},
    }


def _model(*, pieces: list[str] | None = None, responses_api: bool = True):
    def answer(request: httpx.Request) -> httpx.Response:
        if not responses_api:
            return httpx.Response(200, json=_chat_completions_refusal())
        sse = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in _responses_stream(pieces))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())

    transport = httpx.MockTransport(answer)
    return langchain_openai.ChatOpenAI(
        model="gpt-x", api_key="test", use_responses_api=responses_api,
        http_async_client=httpx.AsyncClient(transport=transport), http_client=httpx.Client(transport=transport),
    )


class _Forecast(BaseModel):
    city: str


def _graph(node):
    return (
        StateGraph(MessagesState).add_node("agent", node).add_edge(START, "agent").add_edge("agent", END)
        .compile(checkpointer=InMemorySaver())
    )


async def _stream(graph, *, streaming: bool = True):
    """The events of one turn that sends "hi", as the executor yields them."""
    init_execution_scope()
    message = Message(message_id="m-1", role=Role.ROLE_USER, parts=[Part(text="hi")])
    context = make_mock_request_context(task_id="task-1", context_id="ctx-1", message=message)
    context.current_task = None
    context.metadata = {}
    config = make_execution_config(context_id="ctx-1")
    config.require_state_scope.return_value.key_for.return_value = "thread-1"
    agent_config = Mock()
    agent_config.capabilities.streaming = streaming
    async for event in LangGraphExecutor(compiled_graph=graph, config=agent_config).stream(context, config):
        yield event


async def _run(graph, *, streaming: bool = True) -> list:
    return [event async for event in _stream(graph, streaming=streaming)]


def _chunks(events: list) -> list[tuple[str, bool, bool]]:
    """Every chunk of the streamed answer: its text, whether it appends, whether it is the end mark."""
    return [
        ("".join(part.text for part in event.artifact.parts), event.append, event.last_chunk)
        for event in events
        if isinstance(event, TaskArtifactUpdateEvent) and event.artifact.artifact_id == ArtifactId.STREAM_DELTA.value
    ]


def _messages(events: list) -> list[str]:
    return [
        "".join(part.text for part in event.status.message.parts)
        for event in events
        if isinstance(event, TaskStatusUpdateEvent) and event.status.HasField("message")
    ]


async def test_an_answer_streams_live_once_and_ends_with_the_end_mark():
    """Each delta is a chunk as it arrives, before the node returns; no empty chunk, and no message repeats it."""
    model = _model(pieces=["Hel", "lo ", "world"])
    returned = asyncio.Event()

    async def agent(state: MessagesState) -> dict:
        reply = await model.ainvoke(state["messages"])
        await asyncio.sleep(0.2)
        returned.set()
        return {"messages": [reply]}

    seen_before_return: list[bool] = []
    events = []
    async for event in _stream(_graph(agent)):
        if isinstance(event, TaskArtifactUpdateEvent):
            seen_before_return.append(not returned.is_set())
        events.append(event)

    assert _chunks(events) == [("Hel", False, False), ("lo ", True, False), ("world", True, False), ("", True, True)]
    assert all(seen_before_return)
    assert _messages(events) == []
    assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED


async def test_a_refusal_streams_as_the_answers_text():
    model = _model()

    async def agent(state: MessagesState) -> dict:
        return {"messages": [await model.ainvoke(state["messages"])]}

    events = await _run(_graph(agent))

    assert [text for text, _, last in _chunks(events) if not last] == [REFUSAL]
    assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.skipif(
    _REFUSAL_BLOCK_UNREAD,
    reason="langchain-openai below 1.7.4 does not read the refusal block of this langchain-core",
)
async def test_a_refusal_of_a_structured_answer_fails_the_task_with_its_words():
    structured = _model().with_structured_output(_Forecast)

    async def agent(state: MessagesState) -> dict:
        forecast = await structured.ainvoke(state["messages"])
        return {"messages": [("ai", forecast.city)]}

    with pytest.raises(TaskFailedError) as raised:
        await _run(_graph(agent))

    assert public_reason_of(raised.value) == f"The model refused to answer: {REFUSAL}"


async def test_a_chat_completions_refusal_that_did_not_stream_is_the_answers_text():
    model = _model(responses_api=False)

    async def agent(state: MessagesState) -> dict:
        return {"messages": [await model.ainvoke(state["messages"])]}

    events = await _run(_graph(agent), streaming=False)

    assert _messages(events) == [REFUSAL]
    assert events[-1].status.state == TaskState.TASK_STATE_COMPLETED
