"""What the graph's "messages" stream becomes on the wire.

That stream carries every message a node produced, not only the model's
answer, and a graph that calls a model twice in one turn streams twice. The
chunks of a model call are a section of ``aion:stream-delta``; the section
ends with ``lastChunk`` - on the chunk langchain-core marks last, or on an
empty end mark - and its text is never sent again, nor made a message. The inputs here are the real LangChain message types a
tool-calling agent produces, not mocks: what matters is how the converter
treats each of them.

Model calls that run at once - parallel nodes, subgraphs side by side - send
their chunks interleaved. The task has one streamed answer at a time, so the
streams take turns: the one that started first goes out live, the others
wait and follow as sections of their own.
"""

from __future__ import annotations

from typing import Optional

import pytest
from a2a.types import TaskArtifactUpdateEvent, TaskStatusUpdateEvent
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.types import RetryPolicy

from unittest.mock import Mock, patch

from a2a.types import Artifact, Part
from aion.server.agent.adapters.history import StateMessage

from aion.core.a2a import ArtifactId
from aion.core.a2a.extensions.messaging import MessageActionPayload, ReactionActionPayload
from aion.langgraph.authoring.events.custom_events import (
    ArtifactCustomEvent,
    MessageCustomEvent,
    ReactionCustomEvent,
    ThinkingCustomEvent,
)
from aion.langgraph.authoring.invocation.thread import Thread
from aion.langgraph.server.execution.stream_executor import StreamExecutor
from aion.langgraph.server.execution.event_converter import LangGraphA2AConverter


def _converter() -> LangGraphA2AConverter:
    return LangGraphA2AConverter(task_id="task-1", context_id="ctx-1")


def _chunk(text: str, message_id: str) -> AIMessageChunk:
    return AIMessageChunk(content=text, id=message_id)


def _last(message_id: str) -> AIMessageChunk:
    """The empty chunk langchain-core ends every model stream with."""
    return AIMessageChunk(content="", id=message_id, chunk_position="last")


def _deltas(events) -> list[tuple[str, bool, bool]]:
    """(text, append, last_chunk) of each stream-delta event."""
    return [
        ("".join(part.text for part in event.artifact.parts), event.append, event.last_chunk)
        for event in events
        if isinstance(event, TaskArtifactUpdateEvent) and event.artifact.artifact_id == ArtifactId.STREAM_DELTA.value
    ]


def _artifact_ids(events) -> list[str]:
    return [event.artifact.artifact_id for event in events if isinstance(event, TaskArtifactUpdateEvent)]


def _messages(events) -> list[str]:
    return [
        "".join(part.text for part in event.status.message.parts)
        for event in events
        if isinstance(event, TaskStatusUpdateEvent) and event.status.HasField("message")
    ]


def _state_replies(events):
    return [event.message for event in events if isinstance(event, StateMessage)]


def test_a_tool_result_is_not_sent_as_the_agents_reply() -> None:
    converter = _converter()

    events = converter.convert(
        "messages", ToolMessage(content="72F and sunny", tool_call_id="call-1", name="weather")
    )

    assert events == []


def test_messages_that_are_not_the_agent_speaking_are_not_sent() -> None:
    converter = _converter()

    for message in (HumanMessage(content="hello"), SystemMessage(content="be brief")):
        assert converter.convert("messages", message) == []


def test_a_model_turn_that_only_calls_a_tool_sends_nothing() -> None:
    converter = _converter()
    call = AIMessage(
        content="",
        id="run-1",
        tool_calls=[{"name": "weather", "args": {"city": "Kyiv"}, "id": "call-1"}],
    )

    assert converter.convert("messages", call) == []


def test_a_model_answer_is_sent() -> None:
    converter = _converter()

    events = converter.convert("messages", AIMessage(content="It is sunny.", id="run-2"))

    assert _messages(events) == ["It is sunny."]


def test_one_model_call_streams_as_one_section() -> None:
    converter = _converter()

    events = []
    for text in ("It ", "is ", "sunny."):
        events += converter.convert("messages", _chunk(text, "run-1"))
    events += converter.close_stream()

    assert _deltas(events) == [
        ("It ", False, False),
        ("is ", True, False),
        ("sunny.", True, False),
        ("", True, True),
    ]
    assert _messages(events) == []


def test_a_chunk_under_a_new_id_after_the_last_chunk_opens_a_new_section() -> None:
    """Two calls in one turn - before and after a tool - are two sections.

    LangGraph does not repeat a message whose chunks went out: the first
    call's section ends on its marked last chunk, and the second call's
    chunks open a new one.
    """
    converter = _converter()

    events = []
    events += converter.convert("messages", _chunk("Let me ", "run-1"))
    events += converter.convert("messages", _chunk("check.", "run-1"))
    events += converter.convert("messages", _last("run-1"))
    events += converter.convert(
        "messages", ToolMessage(content="72F", tool_call_id="call-1", name="weather")
    )
    events += converter.convert("messages", _chunk("It is ", "run-2"))
    events += converter.convert("messages", _chunk("72F.", "run-2"))

    assert _deltas(events) == [
        ("Let me ", False, False),
        ("check.", True, False),
        ("", True, True),
        ("It is ", False, False),
        ("72F.", True, False),
    ]
    assert _messages(events) == []


def test_the_closing_message_of_a_model_call_ends_its_section_without_sending_its_text() -> None:
    converter = _converter()

    events = []
    events += converter.convert("messages", _chunk("It ", "run-1"))
    events += converter.convert("messages", _chunk("is sunny.", "run-1"))
    events += converter.convert("messages", AIMessage(content="It is sunny!", id="run-1"))
    events += converter.close_stream()

    assert _deltas(events) == [
        ("It ", False, False),
        ("is sunny.", True, False),
        ("", True, True),
    ]
    assert _messages(events) == []


def test_a_finished_message_of_another_call_ends_the_section_and_is_a_message() -> None:
    """The section ends; the call that did not stream is a message."""
    converter = _converter()

    events = []
    events += converter.convert("messages", _chunk("Checking.", "run-1"))
    events += converter.convert("messages", _last("run-1"))
    events += converter.convert("messages", AIMessage(content="It is sunny.", id="run-2"))

    assert _deltas(events) == [("Checking.", False, False), ("", True, True)]
    assert _messages(events) == ["It is sunny."]


def test_a_model_call_that_streamed_only_a_tool_call_leaves_no_message() -> None:
    converter = _converter()
    call = AIMessageChunk(
        content="",
        id="run-1",
        tool_call_chunks=[{"name": "weather", "args": "{}", "id": "call-1", "index": 0}],
    )

    events = converter.convert("messages", call)
    events += converter.convert("messages", _last("run-1"))
    events += converter.convert("messages", _chunk("Sunny.", "run-2"))

    assert _messages(events) == []
    assert _deltas(events) == [("Sunny.", False, False)]


def test_a_thought_does_not_end_the_graph_section() -> None:
    converter = _converter()

    events = []
    events += converter.convert("messages", _chunk("It ", "run-1"))
    events += converter.convert("custom", ThinkingCustomEvent(text="Looking up the forecast"))
    events += converter.convert("messages", _chunk("is sunny.", "run-1"))
    events += converter.close_stream()

    assert _deltas(events) == [
        ("It ", False, False),
        ("is sunny.", True, False),
        ("", True, True),
    ]
    assert _artifact_ids(events)[1] == ArtifactId.THINKING_DELTA.value


def test_a_reaction_does_not_end_the_graph_section() -> None:
    converter = _converter()
    reaction = ReactionActionPayload(context_id="C1", message_id="m-1", reaction_key="eyes", operation="add")

    events = []
    events += converter.convert("messages", _chunk("It ", "run-1"))
    events += converter.convert("custom", ReactionCustomEvent(payload=reaction))
    events += converter.convert("messages", _chunk("is sunny.", "run-1"))

    assert _artifact_ids(events) == [
        ArtifactId.STREAM_DELTA.value,
        ArtifactId.REACTION.value,
        ArtifactId.STREAM_DELTA.value,
    ]
    assert _deltas(events)[-1] == ("is sunny.", True, False)


def test_a_nodes_message_ends_the_graph_section_and_stays_a_message() -> None:
    """A node emits after the model call it made has ended."""
    converter = _converter()

    events = []
    events += converter.convert("messages", _chunk("Checking.", "run-1"))
    events += converter.convert("messages", _last("run-1"))
    events += converter.convert("custom", MessageCustomEvent(message=AIMessage(content="Done.", id="m-1")))

    assert _deltas(events) == [("Checking.", False, False), ("", True, True)]
    assert _messages(events) == ["Done."]


def test_a_nodes_artifact_ends_the_graph_section() -> None:
    converter = _converter()
    artifact = Artifact(artifact_id="report", name="report", parts=[Part(text="findings")])

    events = []
    events += converter.convert("messages", _chunk("Checking.", "run-1"))
    events += converter.convert("messages", _last("run-1"))
    events += converter.convert("custom", ArtifactCustomEvent(artifact=artifact))

    assert _artifact_ids(events) == [ArtifactId.STREAM_DELTA.value, ArtifactId.STREAM_DELTA.value, "report"]
    assert _deltas(events)[-1] == ("", True, True)


def _feed(converter: LangGraphA2AConverter, *items) -> list:
    """Convert ("messages" | "custom", data) pairs in order."""
    events = []
    for event_type, data in items:
        events += converter.convert(event_type, data)
    return events


def test_two_model_calls_at_once_go_out_one_after_the_other() -> None:
    """The first to start streams live; the other waits and follows as its own section."""
    converter = _converter()

    events = _feed(
        converter,
        ("messages", _chunk("left0 ", "run-L")),
        ("messages", _chunk("right0 ", "run-R")),
        ("messages", _chunk("left1", "run-L")),
        ("messages", _chunk("right1", "run-R")),
        ("messages", _last("run-L")),
        ("messages", _last("run-R")),
    )

    assert _deltas(events) == [
        ("left0 ", False, False),
        ("left1", True, False),
        ("", True, True),
        ("right0 ", False, False),
        ("right1", True, False),
        ("", True, True),
    ]
    assert _messages(events) == []


def test_a_waiting_call_still_running_becomes_the_live_one() -> None:
    """What it said so far goes out when its turn comes, and the rest as it arrives."""
    converter = _converter()

    events = _feed(
        converter,
        ("messages", _chunk("left ", "run-L")),
        ("messages", _chunk("right0 ", "run-R")),
        ("messages", _last("run-L")),
    )
    assert _deltas(events) == [("left ", False, False), ("", True, True), ("right0 ", False, False)]

    events = _feed(converter, ("messages", _chunk("right1", "run-R")), ("messages", _last("run-R")))
    assert _deltas(events) == [("right1", True, False), ("", True, True)]


def test_three_calls_at_once_go_out_in_the_order_they_started() -> None:
    converter = _converter()

    events = _feed(
        converter,
        ("messages", _chunk("a", "run-A")),
        ("messages", _chunk("b", "run-B")),
        ("messages", _chunk("c", "run-C")),
        ("messages", _last("run-C")),
        ("messages", _last("run-B")),
        ("messages", _last("run-A")),
    )

    assert [text for text, _, _ in _deltas(events) if text] == ["a", "b", "c"]
    assert [append for text, append, _ in _deltas(events) if text] == [False, False, False]


def test_a_call_left_waiting_goes_out_when_the_run_ends() -> None:
    """A live stream that never ended does not swallow the one behind it."""
    converter = _converter()

    events = _feed(converter, ("messages", _chunk("left", "run-L")), ("messages", _chunk("right", "run-R")))
    events += converter.close_stream()

    assert _deltas(events) == [("left", False, False), ("", True, True), ("right", False, False), ("", True, True)]


def test_a_call_made_again_after_it_failed_partway_replaces_its_section() -> None:
    """A failed call never sends its last chunk. The section it opened gets no end
    mark; the call made again starts the artifact over and streams live."""
    converter = _converter()

    events = _feed(converter, ("messages", _chunk("Let me che", "run-1")))
    converter.call_failed("run-1", 1)
    events += _feed(converter, ("messages", _chunk("Answer.", "run-2")), ("messages", _last("run-2")))

    assert _deltas(events) == [("Let me che", False, False), ("Answer.", False, False), ("", True, True)]


def test_a_failed_call_stays_live_until_every_chunk_it_sent_arrived() -> None:
    """The failure is reported from the call's callbacks, which can run before the
    graph's stream has carried all of its chunks."""
    converter = _converter()

    events = _feed(converter, ("messages", _chunk("left0 ", "run-L")), ("messages", _chunk("right", "run-R")))
    converter.call_failed("run-L", 2)
    assert _deltas(events) == [("left0 ", False, False)]

    events = _feed(converter, ("messages", _chunk("left1", "run-L")))

    assert _deltas(events) == [("left1", True, False), ("right", False, False)]


def test_calls_waiting_behind_a_failed_one_go_out_before_its_retry() -> None:
    converter = _converter()

    events = _feed(converter, ("messages", _chunk("left", "run-L")), ("messages", _chunk("right", "run-R")))
    converter.call_failed("run-L", 1)
    events += _feed(
        converter,
        ("messages", _chunk("left again", "run-L2")),
        ("messages", _last("run-L2")),
        ("messages", _last("run-R")),
    )

    assert _deltas(events) == [
        ("left", False, False),
        ("right", False, False),
        ("", True, True),
        ("left again", False, False),
        ("", True, True),
    ]


def test_the_section_of_a_call_that_failed_last_gets_no_end_mark() -> None:
    converter = _converter()

    events = _feed(converter, ("messages", _chunk("Let me che", "run-1")))
    converter.call_failed("run-1", 1)
    events += converter.close_stream()

    assert _deltas(events) == [("Let me che", False, False)]


def test_a_message_beside_a_running_stream_leaves_its_section_alone() -> None:
    """A node next to the streaming one replies: a message at once, and the section goes on."""
    converter = _converter()

    events = _feed(
        converter,
        ("messages", _chunk("It ", "run-1")),
        ("custom", MessageCustomEvent(message=AIMessage(content="Meanwhile.", id="m-1"))),
        ("messages", AIMessage(content="Also.", id="run-2")),
        ("messages", _chunk("is sunny.", "run-1")),
        ("messages", _last("run-1")),
    )

    assert _deltas(events) == [("It ", False, False), ("is sunny.", True, False), ("", True, True)]
    assert _messages(events) == ["Meanwhile.", "Also."]


def test_a_thread_stream_beside_a_model_call_waits_with_what_the_thread_sends_after_it() -> None:
    """The thread's stream follows the model's section, and its later message keeps its place after it."""
    converter = _converter()

    events = _feed(
        converter,
        ("messages", _chunk("model ", "run-1")),
        ("custom", MessageCustomEvent(message=AIMessageChunk(content="thread"))),
        ("custom", MessageCustomEvent(message=AIMessage(content="thread", id="m-1"))),
        ("custom", MessageCustomEvent(message=AIMessage(content="Afterwards.", id="m-2"))),
        ("messages", _chunk("answer", "run-1")),
    )
    assert _deltas(events) == [("model ", False, False), ("answer", True, False)]
    assert _messages(events) == []

    events = _feed(converter, ("messages", _last("run-1")))
    assert _deltas(events) == [("", True, True), ("thread", False, False), ("", True, True)]
    assert _messages(events) == ["Afterwards."]


def test_a_model_call_beside_a_thread_stream_waits_for_the_message_that_closes_it() -> None:
    converter = _converter()

    events = _feed(
        converter,
        ("custom", MessageCustomEvent(message=AIMessageChunk(content="thread "))),
        ("messages", _chunk("model", "run-1")),
        ("messages", _last("run-1")),
        ("custom", MessageCustomEvent(message=AIMessageChunk(content="reply"))),
    )
    assert _deltas(events) == [("thread ", False, False), ("reply", True, False)]

    events = _feed(converter, ("custom", MessageCustomEvent(message=AIMessage(content="thread reply", id="m-1"))))
    assert _deltas(events) == [("", True, True), ("model", False, False), ("", True, True)]
    assert _messages(events) == []


def test_a_thread_stream_after_a_thread_reply_opens_a_new_section() -> None:
    """The thread closes its own streams with a message; the next one starts fresh."""
    converter = _converter()

    events = []
    events += converter.convert("custom", MessageCustomEvent(message=AIMessageChunk(content="one")))
    events += converter.convert("custom", MessageCustomEvent(message=AIMessage(content="one", id="m-1")))
    events += converter.convert("custom", MessageCustomEvent(message=AIMessageChunk(content="two")))

    assert _deltas(events) == [("one", False, False), ("", True, True), ("two", False, False)]
    assert _messages(events) == []


async def test_a_thread_streaming_an_iterator_ends_with_the_end_mark_and_no_message() -> None:
    """Thread.reply() with an async iterator, through the converter as the graph would carry it."""
    converter = _converter()
    events: list = []
    thread = Thread(
        context=Mock(inbox=None, event=None),
        context_id="C123",
        parent_context_id=None,
        network="Slack",
        default_reply_target="C123",
    )

    async def answer():
        yield "It "
        yield "is sunny."

    routing = MessageActionPayload(trajectory="conversation", context_id="C123")
    with patch(
        "aion.langgraph.authoring.invocation.thread.get_stream_writer",
        return_value=lambda event: events.extend(converter.convert("custom", event)),
    ):
        await thread.post(answer(), target=routing)

    assert _deltas(events) == [
        ("It ", False, False),
        ("is sunny.", True, False),
        ("", True, True),
    ]
    assert _messages(events) == []
    assert converter.close_stream() == []


class _PlanState(MessagesState):
    plan: Optional[str]


async def _run_graph(*nodes) -> list:
    """Stream a real graph of these nodes, in order, through the adapter."""
    builder = StateGraph(_PlanState)
    previous = START
    for name, node in nodes:
        builder.add_node(name, node)
        builder.add_edge(previous, name)
        previous = name
    executor = StreamExecutor(builder.compile(), _converter())
    return [event async for event in executor.execute({"messages": [HumanMessage(content="hi")]}, {})]


async def test_a_streamed_reply_the_node_keeps_in_state_is_not_sent_again() -> None:
    """The thread delivers each chunk live. The reply the node saves keeps its route and metadata."""
    thread = Thread(
        context=Mock(inbox=None, event=Mock(payload=MessageActionPayload(trajectory="reply", context_id="C123"))),
        context_id="C123",
        parent_context_id=None,
        network="Slack",
        default_reply_target="C123",
    )

    async def answer():
        yield "It "
        yield "is sunny."

    async def respond(state):
        return {"messages": [await thread.reply(answer(), metadata={"source": "forecast"})]}

    events = await _run_graph(("respond", respond))

    assert _deltas(events) == [
        ("It ", False, False),
        ("is sunny.", True, False),
        ("", True, True),
    ]
    assert _messages(events) == []
    [reply] = _state_replies(events)
    assert reply.parts[0].text == "It is sunny."
    assert MessageActionPayload.is_part(reply.parts[-1])
    assert reply.metadata["source"] == "forecast"


async def test_a_reply_without_an_id_the_node_keeps_in_state_is_sent_under_one_id() -> None:
    """A node replies with a message it built, then returns it into ``messages``.

    The explicit delivery gives the message an ID. Saving it in state
    preserves that delivery, including its files.
    """
    thread = Thread(
        context=Mock(inbox=None, event=None),
        context_id="C123",
        parent_context_id=None,
        network="Slack",
        default_reply_target="C123",
    )

    published = []

    async def respond(state):
        message = await thread.reply(AIMessage(content="It is sunny."))
        published.append(message.id)
        return {"messages": [message]}

    events = await _run_graph(("respond", respond))

    carried = [
        event.status.message
        for event in events
        if isinstance(event, TaskStatusUpdateEvent) and event.status.HasField("message")
    ]
    assert [message.parts[0].text for message in carried] == ["It is sunny."]
    assert [message.message_id for message in carried] == published


async def test_an_internal_nodes_answer_reaches_the_client_too() -> None:
    """The contract's deliberate consequence: any node's AI message is a reply."""

    async def planner(state):
        return {"messages": [AIMessage(content="internal plan", id="plan-1")]}

    async def answer(state):
        return {"messages": [AIMessage(content="final answer", id="answer-1")]}

    events = await _run_graph(("planner", planner), ("answer", answer))

    assert _messages(events) == ["internal plan", "final answer"]


async def test_parallel_invocations_of_one_node_publish_separate_multipart_replies() -> None:
    from langgraph.types import Send

    def fan_out(state):
        return [Send("worker", {"label": label}) for label in ("A", "B")]

    async def worker(state):
        label = state["label"]
        return {"messages": [AIMessage(content=label), AIMessage(content=f"{label} details")]}

    builder = StateGraph(MessagesState).add_node("worker", worker)
    builder.add_conditional_edges(START, fan_out, ["worker"])
    executor = StreamExecutor(builder.compile(), _converter())
    events = [event async for event in executor.execute({"messages": [HumanMessage(content="go")]}, {})]
    replies = [event.status.message for event in events if isinstance(event, TaskStatusUpdateEvent)]
    assert sorted([part.text for part in reply.parts] for reply in replies) == [["A", "A details"], ["B", "B details"]]
    assert len({reply.message_id for reply in replies}) == 2


async def test_a_nostream_model_whose_result_is_kept_as_data_stays_internal() -> None:
    """What the README offers for keeping a model's output from the client."""
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    internal = FakeListChatModel(responses=["internal plan"]).with_config(tags=["nostream"])

    async def planner(state):
        return {"plan": (await internal.ainvoke(state["messages"])).text}

    events = await _run_graph(("planner", planner))

    assert events == []


async def test_a_graph_a_node_runs_for_itself_stays_internal_the_same_way() -> None:
    """The README's way holds one level down: the inner model is ``nostream`` and its result stays data."""
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    internal = FakeListChatModel(responses=["internal plan"]).with_config(tags=["nostream"])

    async def think(state):
        return {"plan": (await internal.ainvoke(state["messages"])).text}

    class _Inner(MessagesState):
        plan: str

    inner = StateGraph(_Inner)
    inner.add_node("think", think)
    inner.add_edge(START, "think")
    planner_graph = inner.compile()

    async def planner(state):
        result = await planner_graph.ainvoke({"messages": state["messages"]})
        return {"messages": [AIMessage(content=f"Plan: {result['plan']}", id="answer-1")]}

    events = await _run_graph(("planner", planner))

    assert _deltas(events) == []
    assert _messages(events) == ["Plan: internal plan"]


async def test_a_graph_a_node_runs_for_itself_streams_its_model_otherwise() -> None:
    """Without ``nostream`` the inner model's answer reaches the client, like any node's."""
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    async def think(state):
        return {"messages": [await FakeListChatModel(responses=["inner"]).ainvoke(state["messages"])]}

    inner = StateGraph(MessagesState)
    inner.add_node("think", think)
    inner.add_edge(START, "think")
    planner_graph = inner.compile()

    async def planner(state):
        await planner_graph.ainvoke({"messages": state["messages"]})
        return {"messages": [AIMessage(content="outer", id="answer-1")]}

    events = await _run_graph(("planner", planner))

    assert "".join(text for text, _, _ in _deltas(events)) == "inner"
    assert _messages(events) == ["outer"]


async def test_nostream_alone_still_sends_the_returned_message() -> None:
    """``nostream`` stops the tokens, not the finished message the node returns."""
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    internal = FakeListChatModel(responses=["internal plan"]).with_config(tags=["nostream"])

    async def planner(state):
        return {"messages": [await internal.ainvoke(state["messages"])]}

    events = await _run_graph(("planner", planner))

    assert _deltas(events) == []
    assert _messages(events) == ["internal plan"]


async def test_a_streaming_model_in_a_node_ends_on_its_marked_last_chunk() -> None:
    """A real graph: LangGraph sends the chunks and not the finished message.
    langchain-core marks the model's last chunk, so that chunk ends the section
    and no end mark follows; the chunks say the whole answer."""
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

    model = GenericFakeChatModel(messages=iter([AIMessage(content="It is sunny.")]))

    async def answer(state):
        return {"messages": [await model.ainvoke(state["messages"])]}

    builder = StateGraph(_PlanState)
    builder.add_node("answer", answer)
    builder.add_edge(START, "answer")
    converter = _converter()
    executor = StreamExecutor(builder.compile(), converter)
    events = [event async for event in executor.execute({"messages": [HumanMessage(content="hi")]}, {})]
    events += converter.close_stream()

    deltas = _deltas(events)
    assert len(deltas) > 2
    assert all(last_chunk is False for _, _, last_chunk in deltas[:-1])
    assert deltas[-1][1:] == (True, True)
    assert deltas[-1][0] != ""
    assert "".join(text for text, _, _ in deltas) == "It is sunny."
    assert _messages(events) == []
    [reply] = _state_replies(events)
    assert reply.parts[0].text == "It is sunny."


class _DropsFirstStream(BaseChatModel):
    """Streams part of an answer and fails on its first call, answers whole on the next."""

    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "drops-first-stream"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        raise NotImplementedError

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            yield ChatGenerationChunk(message=AIMessageChunk(content="Let me che"))
            raise ConnectionError("stream dropped")
        yield ChatGenerationChunk(message=AIMessageChunk(content="Answer."))


def _retried_by_the_node(model: BaseChatModel):
    async def answer(state):
        return {"messages": [await model.ainvoke(state["messages"])]}

    return {"retry_policy": RetryPolicy(max_attempts=2, initial_interval=0, jitter=False)}, answer


def _retried_by_the_model(model: BaseChatModel):
    retried = model.with_retry(stop_after_attempt=2, wait_exponential_jitter=False)

    async def answer(state):
        return {"messages": [await retried.ainvoke(state["messages"])]}

    return {}, answer


@pytest.mark.parametrize("retry", [_retried_by_the_node, _retried_by_the_model])
async def test_a_model_call_made_again_after_it_failed_partway_streams_live(retry) -> None:
    """A real graph: the call made again goes out as it streams, not at the end of
    the run, and replaces what the failed call streamed."""
    options, answer = retry(_DropsFirstStream())
    builder = StateGraph(_PlanState)
    builder.add_node("answer", answer, **options)
    builder.add_edge(START, "answer")
    converter = _converter()
    executor = StreamExecutor(builder.compile(), converter)

    events = [event async for event in executor.execute({"messages": [HumanMessage(content="hi")]}, {})]

    assert _deltas(events) == [("Let me che", False, False), ("Answer.", False, False), ("", True, True)]
    assert _deltas(converter.close_stream()) == []


async def test_the_saved_reply_keeps_the_nodes_edits_under_an_a2a_message_id() -> None:
    model = _sunny_model()
    returned = []

    async def answer(state):
        original = await model.ainvoke(state["messages"])
        returned.append(original.id)
        edited = original.model_copy(update={"content": [
            {"type": "text", "text": "Updated forecast."},
            {"type": "file", "url": "https://example.com/forecast.pdf", "mime_type": "application/pdf"},
        ]})
        return {"messages": [edited]}

    events = await _run_graph(("answer", answer))
    assert _sections(events) == ["It is sunny."]
    assert _messages(events) == []
    [reply] = _state_replies(events)
    assert reply.message_id and reply.message_id not in returned
    assert reply.parts[0].text == "Updated forecast."
    assert reply.parts[1].url == "https://example.com/forecast.pdf"


async def test_a_private_subgraphs_streamed_reply_enters_history_only_if_the_parent_keeps_it() -> None:
    model = _sunny_model()

    async def answer(state):
        return {"messages": [await model.ainvoke(state["messages"])]}

    child = StateGraph(MessagesState).add_node("answer", answer).add_edge(START, "answer").compile()

    async def worker(state):
        await child.ainvoke(state)
        return {"plan": "done"}

    events = await _run_graph(("worker", worker))
    assert _sections(events) == ["It is sunny."]
    assert _state_replies(events) == []


def test_serialized_and_repeated_state_writes_record_only_changes_to_this_turns_streamed_reply() -> None:
    converter = _converter()
    previous = AIMessage(content="a previous turn", id="old")
    converter.convert("values", {"messages": [previous]})
    converter.convert("messages", _chunk("draft", "current"))
    current = {"role": "assistant", "id": "current", "content": "saved"}
    messages = [previous, current]
    writes = {"answer": {"messages": messages}}
    [saved] = _state_replies(converter.convert("updates", writes))
    assert saved.message_id and saved.message_id != "current"
    assert [part.text for part in saved.parts] == ["saved"]
    assert converter.convert("updates", writes) == []

    edit = {**current, "content": "edited again"}
    writes = {"edit": {"messages": {"__overwrite__": [edit]}}}
    [edited] = _state_replies(converter.convert("updates", writes))
    assert (edited.message_id, edited.parts[0].text) == (saved.message_id, "edited again")


def _thread() -> Thread:
    return Thread(
        context=Mock(inbox=None, event=None),
        context_id="C123",
        parent_context_id=None,
        network="Slack",
        default_reply_target="C123",
    )


def _sections(events) -> list[str]:
    """The text of each section of ``aion:stream-delta``, in order."""
    sections: list[str] = []
    for text, append, _ in _deltas(events):
        if append:
            sections[-1] += text
        else:
            sections.append(text)
    return sections


def _sunny_model():
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

    return GenericFakeChatModel(messages=iter([AIMessage(content="It is sunny.")]))


async def test_a_thread_streaming_a_models_stream_sends_the_answer_once() -> None:
    """LangGraph streams the model call on its own, and the thread forwards the
    same chunks; the client gets the answer once, as the thread's section."""
    model = _sunny_model()

    async def respond(state):
        return {"messages": [await _thread().reply(model.astream(state["messages"]))]}

    events = await _run_graph(("respond", respond))

    assert _sections(events) == ["It is sunny."]
    assert _deltas(events)[-1][2] is True
    assert _messages(events) == []


async def test_a_thread_streaming_text_taken_from_a_models_stream_sends_it_once() -> None:
    model = _sunny_model()

    async def respond(state):
        async def answer():
            async for chunk in model.astream(state["messages"]):
                yield chunk.text

        return {"messages": [await _thread().reply(answer())]}

    events = await _run_graph(("respond", respond))

    assert _sections(events) == ["It is sunny."]
    assert _messages(events) == []


async def test_a_model_call_the_threads_iterator_does_not_yield_stays_internal() -> None:
    """What the iterator yields is the answer; a model call it makes for itself is not sent."""
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    helper = FakeListChatModel(responses=["internal plan"])

    async def respond(state):
        async def answer():
            await helper.ainvoke(state["messages"])
            yield "It is sunny."

        await _thread().reply(answer())
        return {}

    events = await _run_graph(("respond", respond))

    assert _sections(events) == ["It is sunny."]
    assert _messages(events) == []


async def test_a_model_call_after_the_threads_stream_streams_on_the_graph_as_usual() -> None:
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    model = _sunny_model()
    follow_up = FakeListChatModel(responses=["Anything else?"])

    async def respond(state):
        await _thread().reply(model.astream(state["messages"]))
        return {"messages": [await follow_up.ainvoke(state["messages"])]}

    events = await _run_graph(("respond", respond))

    assert _sections(events) == ["It is sunny.", "Anything else?"]
    assert _messages(events) == []


async def test_a_models_stream_posted_with_a_target_keeps_the_target() -> None:
    """The section the client gets is the thread's, so it carries the target."""
    model = _sunny_model()
    routing = MessageActionPayload(trajectory="reply", context_id="C1", reply_to_message_id="m-1")

    async def respond(state):
        await _thread().post(model.astream(state["messages"]), target=routing)
        return {}

    events = await _run_graph(("respond", respond))
    deltas = [
        event
        for event in events
        if isinstance(event, TaskArtifactUpdateEvent) and event.artifact.artifact_id == ArtifactId.STREAM_DELTA.value
    ]

    assert _sections(events) == ["It is sunny."]
    assert [any(MessageActionPayload.is_part(part) for part in event.artifact.parts) for event in deltas] == [
        True,
        *[False] * (len(deltas) - 1),
    ]


async def test_a_sync_node_emitting_a_models_stream_sends_the_answer_once() -> None:
    from aion.langgraph.authoring import emit_message

    model = _sunny_model()

    def respond(state, writer):
        return {"messages": [emit_message(writer, model.stream(state["messages"]))]}

    events = await _run_graph(("respond", respond))

    assert _sections(events) == ["It is sunny."]
    assert _messages(events) == []


async def test_a_node_awaiting_aemit_message_on_a_models_stream_sends_the_answer_once() -> None:
    from aion.langgraph.authoring import aemit_message

    model = _sunny_model()

    async def respond(state, writer):
        return {"messages": [await aemit_message(writer, model.astream(state["messages"]))]}

    events = await _run_graph(("respond", respond))

    assert _sections(events) == ["It is sunny."]
    assert _messages(events) == []


async def test_a_node_emitting_each_chunk_of_a_models_stream_sends_the_answer_once() -> None:
    """The node reads the stream itself, so LangGraph streams the call as well;
    the server sends the call from the graph's stream and leaves out the node's copy."""
    from aion.langgraph.authoring import emit_message

    model = _sunny_model()

    def respond(state, writer):
        for chunk in model.stream(state["messages"]):
            emit_message(writer, chunk)
        return {}

    events = await _run_graph(("respond", respond))

    assert _sections(events) == ["It is sunny."]
    assert _messages(events) == []


async def test_a_node_emitting_the_result_of_a_streamed_call_does_not_send_it_again() -> None:
    from aion.langgraph.authoring import emit_message

    model = _sunny_model()

    async def respond(state, writer):
        emit_message(writer, await model.ainvoke(state["messages"]))
        return {}

    events = await _run_graph(("respond", respond))

    assert _sections(events) == ["It is sunny."]
    assert _messages(events) == []


def test_a_nodes_copy_of_a_streamed_call_produces_no_event() -> None:
    converter = _converter()
    events = converter.convert("messages", _chunk("It is ", "run-1"))
    events += converter.convert("custom", MessageCustomEvent(message=_chunk("It is ", "run-1")))
    events += converter.convert("messages", _chunk("sunny.", "run-1"))
    events += converter.convert("custom", MessageCustomEvent(message=_chunk("sunny.", "run-1")))
    events += converter.convert("custom", MessageCustomEvent(message=AIMessage(content="It is sunny.", id="run-1")))
    events += converter.close_stream()

    assert _deltas(events) == [("It is ", False, False), ("sunny.", True, False), ("", True, True)]
    assert _messages(events) == []


async def test_a_models_stream_read_before_the_thread_gets_it_still_goes_out_once() -> None:
    """The call started before the thread reads it, so LangGraph streams it: the
    client gets that section, and neither the thread's chunks nor its whole message."""
    model = _sunny_model()

    async def respond(state):
        stream = model.astream(state["messages"])
        first = await anext(stream)

        async def answer():
            yield first
            async for chunk in stream:
                yield chunk

        await _thread().reply(answer())
        return {}

    events = await _run_graph(("respond", respond))

    assert _sections(events) == ["It is sunny."]
    assert _messages(events) == []


class _RespondsLikeTheResponsesApi(BaseChatModel):
    """Streams as ``ChatOpenAI`` does on the OpenAI Responses API.

    The first chunk carries no content and the response's id; the rest
    carry no id of their own, so langchain-core gives them the call's; a
    text output ends with a text block whose text is empty. The finished
    message takes the response's id back.
    """

    blocks: list[dict]

    @property
    def _llm_type(self) -> str:
        return "responds-like-the-responses-api"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        raise NotImplementedError

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        yield ChatGenerationChunk(message=AIMessageChunk(content=[], id="resp_1"))
        for block in self.blocks:
            yield ChatGenerationChunk(message=AIMessageChunk(content=[{**block, "index": 0}]))


def _text(*pieces: str) -> list[dict]:
    return [*({"type": "text", "text": piece} for piece in pieces), {"type": "text", "text": "", "id": "msg_1"}]


async def _run_live(model: BaseChatModel) -> list:
    """Stream a real graph whose node returns only once the client got the first chunk of its model's answer."""
    import asyncio

    first_chunk_sent = asyncio.Event()

    async def answer(state):
        reply = await model.ainvoke(state["messages"])
        await asyncio.wait_for(first_chunk_sent.wait(), timeout=5)
        return {"messages": [reply]}

    builder = StateGraph(_PlanState)
    builder.add_node("answer", answer)
    builder.add_edge(START, "answer")
    converter = _converter()
    events = []
    async for event in StreamExecutor(builder.compile(), converter).execute(
            {"messages": [HumanMessage(content="hi")]}, {}):
        events.append(event)
        if _deltas([event]):
            first_chunk_sent.set()
    return events + converter.close_stream()


async def test_a_responses_api_answer_streams_live_and_once() -> None:
    """The content-less first chunk does not start the stream, the empty text block
    is no chunk, and the finished message under the response's id ends the stream."""
    events = await _run_live(_RespondsLikeTheResponsesApi(blocks=_text("Hel", "lo ", "world")))

    assert _deltas(events) == [("Hel", False, False), ("lo ", True, False), ("world", True, False), ("", True, True)]
    assert _messages(events) == []
    [reply] = _state_replies(events)
    assert reply.parts[0].text == "Hello world"


async def test_a_responses_api_refusal_streams_as_text() -> None:
    events = await _run_live(
        _RespondsLikeTheResponsesApi(blocks=[{"type": "refusal", "refusal": "I can't help with that."}])
    )

    assert _deltas(events) == [("I can't help with that.", False, False), ("", True, True)]
    assert _messages(events) == []


def test_a_call_without_content_does_not_hold_a_stream_beside_it() -> None:
    """A model call that only calls a tool sends chunks with nothing to show; a call
    streaming text beside it goes out live."""
    converter = _converter()
    tool_call = AIMessageChunk(
        content="", id="run-tool",
        tool_call_chunks=[{"name": "weather", "args": "", "id": "call-1", "index": 0}],
    )

    events = converter.convert("messages", tool_call)
    events += converter.convert("messages", _chunk("It is sunny.", "run-text"))

    assert _deltas(events) == [("It is sunny.", False, False)]


def test_the_finished_message_under_another_id_of_the_call_ends_its_stream() -> None:
    converter = _converter()

    events = converter.convert("messages", AIMessageChunk(content=[], id="resp_1"))
    events += converter.convert("messages", _chunk("It is sunny.", "lc_run--1"))
    events += converter.convert("messages", _last("lc_run--1"))
    converter.same_call({"resp_1", "lc_run--1"})
    events += converter.convert("messages", AIMessage(content="It is sunny.", id="resp_1"))
    events += converter.close_stream()

    assert _deltas(events) == [("It is sunny.", False, False), ("", True, True)]
    assert _messages(events) == []
