"""The reply a real graph sends, the task it stores, and the answer that refers to it."""

from types import SimpleNamespace
from uuid import UUID

import pytest
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import Artifact, Message, Part, Role, Task, TaskState, TaskStatus, TaskStatusUpdateEvent
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import START, MessagesState, StateGraph

from aion.core.a2a import A2AOutbox, ArtifactId
from aion.core.a2a.enums import A2AMetadataKey
from aion.langgraph.authoring import emit_artifact
from aion.langgraph.server.execution.event_converter import LangGraphA2AConverter
from aion.langgraph.server.execution.result_handler import ExecutionResultHandler
from aion.langgraph.server.execution.stream_executor import StreamExecutor
from aion.server.agent.execution.event_pipeline import AionEventPipeline
from aion.server.agent.execution.scope import clear_execution_scope, init_execution_scope, set_task_manager
from aion.server.tasks.task_manager import AionTaskManager
from tests.unit.support.events import RecordingQueue


class GraphState(MessagesState, total=False):
    a2a_outbox: A2AOutbox
    scratch: AIMessage


async def _run(*nodes, history=()):
    graph = StateGraph(GraphState)
    previous = START
    for node in nodes:
        graph.add_node(node)
        graph.add_edge(previous, node.__name__)
        previous = node.__name__
    converter = LangGraphA2AConverter("task", "context")
    executor = StreamExecutor(graph.compile(), converter)
    manager = AionTaskManager(
        task_store=InMemoryTaskStore(), context=ServerCallContext(),
        task_id="task", context_id="context", initial_message=None,
    )

    class Queue(RecordingQueue):
        async def enqueue_event(self, event):
            await super().enqueue_event(event)
            await manager.process(event)

    queue = Queue()
    pipeline = AionEventPipeline(queue, TaskUpdater(queue, "task", "context"), None, task_started=True)
    request = Message(
        message_id="user", task_id="task", context_id="context", role=Role.ROLE_USER, parts=[Part(text="go")],
    )
    initial = Task(
        id="task", context_id="context", history=[request], status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    init_execution_scope()
    try:
        set_task_manager(manager)
        await manager.save_task_event(initial)
        inputs = {"messages": [*history, HumanMessage(content="go", id="user")]}
        async for event in executor.execute(inputs, {}):
            await pipeline.process(event)
        for event in converter.close_stream():
            await pipeline.process(event)
        result = ExecutionResultHandler().handle(
            executor.result, None, SimpleNamespace(current_task=initial), "task", "context",
        )
        for event in result:
            await pipeline.process(event)
        await pipeline.process(converter.convert_complete())
        return await manager.get_task(), queue.events
    finally:
        clear_execution_scope()


def _live_replies(events):
    return [event.status.message for event in events
            if isinstance(event, TaskStatusUpdateEvent) and event.status.HasField("message")]


async def test_one_node_write_has_one_history_entry_and_one_linked_multipart_answer():
    async def answer(state):
        return {"messages": [
            *state["messages"],
            AIMessage(id="lc-one", content="First"),
            AIMessage(id="tools", content="", tool_calls=[{"name": "lookup", "args": {}, "id": "call"}]),
            AIMessage(id="lc-two", content=[
                {"type": "reasoning", "reasoning": "private"},
                {"type": "text", "text": "Second"},
                {"type": "image", "url": "https://example.com/diagram.png", "mime_type": "image/png"},
            ]),
        ]}

    stored, events = await _run(answer, history=[AIMessage(id="old", content="Prior turn")])
    user, reply = stored.history
    assert user.message_id == "user" and reply.role == Role.ROLE_AGENT
    assert UUID(reply.message_id).version == 4
    assert _live_replies(events) == [reply]
    text, second, image = reply.parts
    assert (text.text, second.text, image.url) == ("First", "Second", "https://example.com/diagram.png")
    artifact, = stored.artifacts
    assert artifact.artifact_id == ArtifactId.ASSISTANT_ANSWER.value
    assert artifact.metadata[A2AMetadataKey.SOURCE_MESSAGE_ID.value] == reply.message_id
    assert list(artifact.parts) == list(reply.parts)


async def test_a_mixed_write_sends_only_new_text_live_and_stores_the_complete_edited_reply():
    async def answer(state):
        model = FakeListChatModel(responses=["streamed draft"])
        streamed = await model.ainvoke(state["messages"])
        return {"messages": [streamed.model_copy(update={"content": "Edited"}), AIMessage(content="After")]}

    stored, events = await _run(answer)
    _, reply = stored.history
    assert [part.text for part in reply.parts] == ["Edited", "After"]
    live, = _live_replies(events)
    assert live.message_id == reply.message_id and [p.text for p in live.parts] == ["After"]
    delta, = stored.artifacts
    assert (delta.artifact_id, delta.parts[0].text) == (ArtifactId.STREAM_DELTA.value, "streamed draft")


async def test_two_streamed_messages_are_one_history_reply_without_an_extra_assistant_answer():
    async def answer(state):
        model = FakeListChatModel(responses=["One", "Two"])
        first = await model.ainvoke(state["messages"])
        second = await model.ainvoke(state["messages"])
        return {"messages": [second, first]}

    stored, events = await _run(answer)
    _, reply = stored.history
    assert [part.text for part in reply.parts] == ["Two", "One"]
    assert _live_replies(events) == []
    delta, = stored.artifacts
    assert (delta.artifact_id, delta.parts[0].text) == (ArtifactId.STREAM_DELTA.value, "Two")


@pytest.mark.parametrize("serialize", [False, True])
async def test_a_subgraphs_other_messages_precede_the_parents_grouped_reply(serialize):
    async def child_answer(state):
        return {"messages": [AIMessage(content="Progress"), AIMessage(content="Exported")]}

    child = StateGraph(MessagesState).add_node(child_answer).add_edge(START, "child_answer").compile()

    async def answer(state):
        result = await child.ainvoke(state)
        exported = result["messages"][-1]
        if serialize:
            return {"messages": [{"role": "assistant", "content": "First"}, ("assistant", "Second")]}
        return {"messages": [exported, AIMessage(content="Second")]}

    stored, _ = await _run(answer)
    replies = [[p.text for p in msg.parts] for msg in stored.history if msg.role == Role.ROLE_AGENT]
    assert replies == (
        [["Progress"], ["Exported"], ["First", "Second"]] if serialize else [["Progress"], ["Exported", "Second"]]
    )
    assert stored.artifacts[0].metadata[A2AMetadataKey.SOURCE_MESSAGE_ID.value] == stored.history[-1].message_id


async def test_an_edit_to_a_member_preserves_its_siblings_and_a_later_write_has_a_separate_id():
    async def answer(state):
        return {"messages": [AIMessage(content="Draft", id="first"), AIMessage(content="Sibling", id="sibling")]}

    async def edit(state):
        return {"messages": [AIMessage(content="Final", id="first")]}

    async def followup(state):
        return {"messages": [*state["messages"], ("assistant", "Follow up"), {"role": "assistant", "content": "Details"}]}

    stored, events = await _run(answer, edit, followup)
    _, first, second = stored.history
    assert [p.text for p in first.parts] == ["Final", "Sibling"]
    assert [p.text for p in second.parts] == ["Follow up", "Details"]
    assert [m.message_id for m in _live_replies(events)] == [first.message_id, second.message_id]
    assert first.message_id != second.message_id
    assert stored.artifacts[0].metadata[A2AMetadataKey.SOURCE_MESSAGE_ID.value] == second.message_id


@pytest.mark.parametrize("via_outbox", [False, True])
async def test_a_manual_answer_can_stand_alone_or_coexist_with_an_unlinked_history_reply(via_outbox):
    artifact = Artifact(artifact_id=ArtifactId.ASSISTANT_ANSWER.value, parts=[Part(text="Manual answer")])

    async def answer(state, writer):
        if via_outbox:
            patch = Task(artifacts=[artifact], status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED))
            return {"a2a_outbox": A2AOutbox(task=patch)}
        emit_artifact(writer, artifact)
        return {"messages": [AIMessage(content="A status"), AIMessage(content="More detail")]}

    stored, _ = await _run(answer)
    saved, = stored.artifacts
    assert saved.artifact_id == artifact.artifact_id and list(saved.parts) == list(artifact.parts)
    assert A2AMetadataKey.SOURCE_MESSAGE_ID.value not in saved.metadata
    assert [[p.text for p in m.parts] for m in stored.history if m.role == Role.ROLE_AGENT] == (
        [] if via_outbox else [["A status", "More detail"]]
    )
