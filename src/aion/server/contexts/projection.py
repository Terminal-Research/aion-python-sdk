"""Construct the conversation history returned for one GetContext task."""

import hashlib
import json
import logging
import uuid
from functools import lru_cache

from a2a.types import Message, Part, Role, Task, TaskState

from aion.core.a2a.content import is_conversation_message
from aion.core.a2a.enums import A2AMetadataKey, ArtifactId
from aion.core.constants import MESSAGE_ACTION_PAYLOAD_SCHEMA_V1, MESSAGING_EXTENSION_URI_V1


@lru_cache(maxsize=1024)
def _warn_invalid_source(task_id: str, source_id: str) -> None:
    logging.getLogger(__name__).warning(
        "GetContext could not resolve the answer source to an agent message (task=%r, source=%r)",
        task_id, source_id,
    )


def _is_action(part: Part) -> bool:
    extension = part.metadata.fields.get(MESSAGING_EXTENSION_URI_V1)
    schema = extension.struct_value.fields.get("schema") if extension else None
    return schema is not None and schema.string_value == MESSAGE_ACTION_PAYLOAD_SCHEMA_V1


def context_history(task: Task) -> list[Message]:
    """Return recorded conversation messages plus an eligible final artifact reply."""
    history = [message for message in task.history if is_conversation_message(message)]
    artifacts = {artifact.artifact_id: artifact for artifact in task.artifacts}
    answer = artifacts.get(ArtifactId.ASSISTANT_ANSWER.value)
    if answer is not None:
        pointer = answer.metadata.fields.get(A2AMetadataKey.SOURCE_MESSAGE_ID.value)
        if pointer is not None:
            if any(m.role == Role.ROLE_AGENT and m.message_id == pointer.string_value for m in history):
                answer = None
            else:
                _warn_invalid_source(task.id, pointer.string_value[:128])

    if task.status.state != TaskState.TASK_STATE_COMPLETED or not history or history[-1].role != Role.ROLE_USER:
        return history
    artifact = answer if answer is not None else artifacts.get(ArtifactId.STREAM_DELTA.value)
    if artifact is None:
        return history
    parts = [p for p in artifact.parts if not _is_action(p)]
    if artifact.artifact_id == ArtifactId.STREAM_DELTA.value:
        parts = [Part(text="".join(p.text for p in parts if p.WhichOneof("content") == "text"))]
    if not any(p.WhichOneof("content") is not None and
               (p.WhichOneof("content") != "text" or p.text.strip()) for p in parts):
        return history

    # Preserve the control plane's name-based ID for the same task and user turn.
    key = json.dumps(["aion:GetContext:reply:v1", task.context_id, task.id, history[-1].message_id],
                     ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    message_id = uuid.UUID(bytes=hashlib.md5(key, usedforsecurity=False).digest(), version=3)
    return [*history, Message(message_id=str(message_id), task_id=task.id, context_id=task.context_id,
                              role=Role.ROLE_AGENT, parts=parts)]
