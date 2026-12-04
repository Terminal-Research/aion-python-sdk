"""The read-only, completed-task reply used by GetContext."""

import pytest
from a2a.types import Artifact, Message, Part, Role, Task, TaskState, TaskStatus

from aion.core.a2a.enums import ArtifactId
from aion.core.constants import MESSAGE_ACTION_PAYLOAD_SCHEMA_V1, MESSAGING_EXTENSION_URI_V1
from aion.server.contexts.projection import context_history


def message(message_id, role):
    return Message(message_id=message_id, role=role, parts=[Part(text=message_id)])


def snapshot(*artifacts):
    return Task(id="task", context_id="ctx", status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
                history=[message("u1", Role.ROLE_USER), message("a1", Role.ROLE_AGENT), message("u2", Role.ROLE_USER)],
                artifacts=list(artifacts))


def test_linked_earlier_answer_falls_back_to_final_stream_without_writing_history():
    answer = Artifact(artifact_id=ArtifactId.ASSISTANT_ANSWER.value, parts=[Part(text="old")])
    answer.metadata.update({"aion:sourceMessageId": "a1"})
    route = Part(text="hidden")
    route.metadata.update({MESSAGING_EXTENSION_URI_V1: {"schema": MESSAGE_ACTION_PAYLOAD_SCHEMA_V1}})
    stream = Artifact(artifact_id=ArtifactId.STREAM_DELTA.value, parts=[Part(text="new"), route, Part(text=" reply")])
    task = snapshot(answer, stream)
    reply = context_history(task)[-1]
    assert reply.message_id == "885a7267-fd6b-3387-80ad-0692d72183a5"
    assert (reply.task_id, reply.context_id, reply.role) == ("task", "ctx", Role.ROLE_AGENT)
    assert list(reply.parts) == [Part(text="new reply")]
    assert len(task.history) == 3 and context_history(task)[-1] == reply


def test_manual_answer_keeps_ordered_parts_and_empty_answer_suppresses_stream():
    answer = Artifact(artifact_id=ArtifactId.ASSISTANT_ANSWER.value, parts=[Part(url="https://example.org/a"), Part(text="report")])
    stream = Artifact(artifact_id=ArtifactId.STREAM_DELTA.value, parts=[Part(text="stream")])
    assert context_history(snapshot(stream, answer))[-1].parts == answer.parts
    answer.ClearField("parts")
    answer.parts.append(Part(text="  "))
    assert len(context_history(snapshot(answer, stream))) == 3


@pytest.mark.parametrize("state", [state for state in TaskState.values() if state != TaskState.TASK_STATE_COMPLETED])
def test_other_states_never_project_partial_artifacts(state):
    task = snapshot(Artifact(artifact_id=ArtifactId.STREAM_DELTA.value, parts=[Part(text="partial")]))
    task.status.state = state
    assert context_history(task) == list(task.history)
