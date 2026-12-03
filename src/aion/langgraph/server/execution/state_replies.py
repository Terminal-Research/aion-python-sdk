"""Map a parent node's messages write to an ordered multipart A2A reply."""

from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from a2a.types import Message, Part, Role, TaskState, TaskStatus, TaskStatusUpdateEvent
from langchain_core.messages import AIMessage
from langchain_core.messages.utils import convert_to_messages, message_chunk_to_message
from langgraph import types as graph_types

from aion.server.agent.adapters.history import StateMessage

from ..converters.lc_to_a2a import LcToA2AConverter


def written_ai_messages(value: Any) -> list[AIMessage]:
    """Read assistant messages in reducer order, including serialized and Overwrite inputs."""
    if isinstance(value, getattr(graph_types, "Overwrite", ())):
        value = value.value
    elif isinstance(value, dict) and value.get("type") == "__overwrite__":
        value = value.get("value")
    elif isinstance(value, dict) and "__overwrite__" in value:
        value = value["__overwrite__"]
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], str):
        value = [value]
    candidates = value if isinstance(value, (list, tuple)) else [value]
    messages = []
    for item in candidates:
        if isinstance(item, dict) and item.get("role", item.get("type")) in ("assistant", "ai") and "content" in item:
            item = convert_to_messages([item])[0]
        elif isinstance(item, (tuple, list)) and len(item) == 2 and item[0] in ("assistant", "ai"):
            item = convert_to_messages([item])[0]
        if isinstance(item, AIMessage):
            messages.append(message_chunk_to_message(item))
    return messages


@dataclass
class _Reply:
    """LangGraph identifies edits by source ID. A2A identifies the whole reply by its own ID."""

    id: str = field(default_factory=lambda: str(uuid4()))
    parts_by_source: dict[str, list[Part]] = field(default_factory=dict)

    @property
    def parts(self) -> list[Part]:
        return [part for parts in self.parts_by_source.values() for part in parts]


class StateReplies:
    """Keep the membership of this turn's replies so an edit preserves its siblings and position."""

    def __init__(self, task_id: str, context_id: str):
        self._task_id = task_id
        self._context_id = context_id
        self._by_source: dict[str, _Reply] = {}
        self._checkpoint_ids: set[str] = set()

    def observe_state(self, state: Any) -> None:
        """Remember IDs already in the checkpoint; a node may return its entire input history."""
        if isinstance(state, dict) and "messages" in state:
            items = state["messages"]
            self._checkpoint_ids.clear()
            for item in items if isinstance(items, (list, tuple)) else [items]:
                source_id = item.get("id") if isinstance(item, dict) else getattr(item, "id", None)
                if source_id:
                    self._checkpoint_ids.add(source_id)

    def write(
        self, messages: list[AIMessage], streamed: Collection[str], following_ids: tuple[str, ...] = (),
    ) -> list[StateMessage | TaskStatusUpdateEvent]:
        """Publish new parts once and retain the complete reply under the same ID when it changes."""
        # The messages reducer keeps the last content assigned to each ID at its first position.
        sources = {message.id or str(uuid4()): message for message in messages}
        new = _Reply()
        changed: dict[str, _Reply] = {}
        live: list[Part] = []
        for source_id, message in sources.items():
            reply = self._by_source.get(source_id)
            if reply is None and source_id in self._checkpoint_ids:
                continue
            parts = LcToA2AConverter.from_message(message)
            if not parts:
                continue
            if reply is None:
                reply = self._by_source[source_id] = new
                if source_id not in streamed:
                    live.extend(parts)
            if reply.parts_by_source.get(source_id) != parts:
                reply.parts_by_source[source_id] = parts
                changed[reply.id] = reply

        events = [StateMessage(self._message(reply.id, reply.parts)) for reply in changed.values() if reply is not new]
        if new.parts_by_source:
            if live:
                events.append(TaskStatusUpdateEvent(
                    task_id=self._task_id,
                    context_id=self._context_id,
                    status=TaskStatus(state=TaskState.TASK_STATE_WORKING, message=self._message(new.id, live)),
                ))
            if live != new.parts:
                events.append(StateMessage(self._message(new.id, new.parts), following_ids))
        return events

    def _message(self, message_id: str, parts: list[Part]) -> Message:
        return Message(task_id=self._task_id, context_id=self._context_id, role=Role.ROLE_AGENT,
                       message_id=message_id, parts=parts)
