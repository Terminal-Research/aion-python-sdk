"""Converts LangGraph events directly to A2A protocol events."""

import logging
import uuid
from a2a.types import (
    Artifact,
    Message,
    Part,
    Role,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from aion.core.a2a import ArtifactId, ArtifactName, question_metadata
from aion.core.a2a.deltas import stream_delta_chunk, stream_delta_end, thinking_delta
from aion.core.a2a.metadata import agent_metadata
from aion.core.a2a.extensions.messaging import MessageActionPayload
from aion.core.agent.invocation.card import Card
from aion.core.agent.invocation.card.utils import build_card_a2a_part
from aion.core.constants import (
    CARDS_EXTENSION_URI_V1,
    MESSAGING_EXTENSION_URI_V1,
    REACTION_ACTION_PAYLOAD_SCHEMA_V1,
)
from aion.langgraph.authoring.events.custom_events import (
    ArtifactCustomEvent,
    CardCustomEvent,
    MessageCustomEvent,
    ReactionCustomEvent,
    ThinkingCustomEvent,
)
from aion.server.agent.adapters.history import StateMessage
from collections.abc import Collection, Sequence
from google.protobuf import json_format, struct_pb2
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langgraph.types import Interrupt
from pydantic_core import to_jsonable_python
from typing import Any, Optional

from . import hitl
from .state_replies import StateReplies, written_ai_messages
from ..converters.lc_to_a2a import LcToA2AConverter

LangChainAgentMessage = AIMessage | AIMessageChunk
SupportedCustomEvents = (
    ArtifactCustomEvent | CardCustomEvent | MessageCustomEvent | ReactionCustomEvent | ThinkingCustomEvent
)

A2AAgentEvent = TaskStatusUpdateEvent | TaskArtifactUpdateEvent | StateMessage

logger = logging.getLogger(__name__)

THREAD_STREAM = "aion:thread"
"""Key of the stream ``Thread.reply()`` makes of an async iterator; a model call's key is its message id."""


class LangGraphA2AConverter:
    """Converts LangGraph events directly to A2A protocol events.

    Single converter that handles all LangGraph event types and produces
    A2A events without an intermediate ExecutionEvent representation.

    A task has one streamed answer at a time: ``aion:stream-delta`` is one
    artifact with one open section. Streams that run at once - the model
    calls of parallel nodes or subgraphs, a ``Thread.reply()`` iterator
    beside them - therefore take turns. The stream that started first is
    live and its chunks go out as they come; the chunks of every other
    stream are held, and once the live one has ended the next goes out as a
    section of its own, in the order the streams started. Each answer
    reaches the client whole, and the task keeps the section that ended
    last, as it does after model calls made one after another.

    A stream starts with its first chunk that has something to show. A
    model call can stream under more than one message id: the OpenAI
    Responses API sends its first chunk, which carries no content, under the
    response's id, the rest under the id langchain-core gives the call, and
    the finished message under the response's id again. The ids of one call
    are one stream (``same_call``).

    A model call that fails partway ends its stream as well, once every
    chunk it sent has arrived (``call_failed``). Its section gets no end
    mark: what it streamed is not an answer, and the next section - the
    call made again by a retry or a fallback, or the next stream - starts
    the artifact over and replaces it.
    """

    def __init__(self, task_id: str, context_id: str):
        self._task_id = task_id
        self._context_id = context_id
        # The open section of `aion:stream-delta`, and whether its last chunk
        # already said so.
        self._section_open = False
        self._section_ended = False
        # The live stream: a model call of the graph's "messages" stream, by
        # its message id, or the thread's (THREAD_STREAM); None when no
        # stream is running. A model call's stream is done once its last
        # chunk arrived; the thread's is done with the message that closes it.
        self._live: Optional[str] = None
        self._live_done = False
        # What the streams that wait for the live one sent, by stream, in the
        # order the streams started.
        self._waiting: dict[str, list[Any]] = {}
        # Model calls that failed after they streamed, by message id: how many
        # chunks each sent before it failed. Such a call never sends its last
        # chunk; its stream has ended once that many of its chunks arrived,
        # as counted in `_chunks_seen`.
        self._failed_calls: dict[str, int] = {}
        self._chunks_seen: dict[str, int] = {}
        # The message ids of one model call, by each of them (`same_call`).
        self._call_ids: dict[str, frozenset[str]] = {}
        # Ids of the messages that ended a section. A node that keeps such a
        # message in the graph's state makes LangGraph send it again on the
        # "messages" stream; that copy is the same answer, not a new reply.
        self._section_closer_ids: set[str] = set()
        # Ids of the model calls the graph's "messages" stream carried chunks
        # of. A node that emits the chunks or the result of such a call itself
        # sends a copy of what goes out from that stream already.
        self._graph_call_ids: set[str] = set()
        # An explicit streamed reply can carry a destination and author
        # metadata that are outside the LangChain message kept in state.
        self._stream_delivery: dict[str, tuple[MessageActionPayload | None, dict | None]] = {}
        self._thread_chunk_ids: set[str | None] = set()
        self._state_replies = StateReplies(task_id, context_id)
        self._pending_messages: dict[str, AIMessage] = {}
        self._callback_runs: dict[str, str] = {}
        self._pending_writes: list[list[AIMessage]] = []
        # An explicit delivery already has a public ID (and possibly a destination).
        self._explicit_messages: dict[str, MessageCustomEvent] = {}
        self._recorded_replies: dict[str, Message] = {}
        # Message id of the stream that opened the latest section of
        # `aion:stream-delta`: the reply a value returned by the graph
        # stands for when the run streamed (`returned_reply`).
        self._latest_section_source: Optional[str] = None

    def convert(self, event_type: str, event_data: Any) -> list[A2AAgentEvent]:
        """Convert a LangGraph event to zero or more A2A events.

        Args:
            event_type: LangGraph event type (messages, custom, values, updates).
            event_data: LangGraph event data.

        Returns:
            List of A2A events (may be empty for skipped event types).
        """
        # A model call can fail between two events (`call_failed`): the
        # streams that waited for it go out before anything that came later.
        events = self._release_waiting()
        if event_type == "messages":
            if isinstance(event_data, AIMessageChunk) and event_data.id:
                self._chunks_seen[event_data.id] = self._chunks_seen.get(event_data.id, 0) + 1
            return events + self._convert_graph_message(event_data) + self._release_waiting()
        elif event_type == "custom":
            events += self._convert_custom(event_data) + self._release_waiting()
            for event in events:
                if isinstance(event, TaskStatusUpdateEvent) and event.status.HasField("message"):
                    reply = event.status.message
                    if reply.message_id in self._explicit_messages:
                        self._recorded_replies[reply.message_id] = reply
            return events
        elif event_type == "updates":
            return events + self._state_messages(event_data)
        elif event_type == "values":
            events += self.flush_graph_messages()
            self._callback_runs.clear()
            self._state_replies.observe_state(event_data)
            return events
        else:
            logger.warning(f"Unknown LangGraph event type: {event_type}")
            return events

    def graph_message(self, message: AIMessage, node_run: str) -> list[A2AAgentEvent]:
        """Forward tokens live. Hold complete callbacks for the write that supplies their grouping."""
        self._callback_runs[message.id] = node_run
        if isinstance(message, AIMessageChunk):
            return self.convert("messages", message)
        self._pending_messages[message.id] = message
        return []

    def flush_graph_messages(self, runs: set[str] | None = None) -> list[A2AAgentEvent]:
        """Deliver callbacks outside messages writes, preserving their order before the node's reply."""
        events = []
        for source_id, message in list(self._pending_messages.items()):
            if runs is not None and self._callback_runs[source_id] not in runs:
                continue
            del self._pending_messages[source_id]
            if source_id in self._explicit_messages:
                continue
            for event in self.convert("messages", message):
                if (isinstance(event, TaskStatusUpdateEvent) and event.status.message.message_id == source_id
                        and source_id not in self._stream_delivery):
                    events.extend(self._state_replies.write([message], ()))
                else:
                    events.append(event)
        if runs is None:
            writes, self._pending_writes = self._pending_writes, []
            for messages in writes:
                events.extend(self._record_write(messages))
        return events

    def _state_messages(self, updates: Any) -> list[A2AAgentEvent]:
        """Group each parent write independently, including concurrent invocations of the same node."""
        if not isinstance(updates, dict):
            return []
        events = []
        for writes in updates.values():
            for write in writes if isinstance(writes, list) else [writes]:
                if isinstance(write, dict) and "messages" in write:
                    events.extend(self._saved_replies(written_ai_messages(write["messages"])))
        return events

    def returned_reply(self, reply: str | AIMessage) -> list[A2AAgentEvent]:
        """Record what a graph returned as its answer - the value of a Functional API ``@entrypoint``.

        The value is the run's reply, as a node's write to ``messages`` is
        for a ``StateGraph``, and goes the same way: a message the run did
        not stream goes out as a message; one it streamed is written to the
        task's history without being sent again. A returned ``AIMessage`` is
        matched to its stream by its id. Text is the answer of the latest
        section the run streamed, when there is one, and keeps the text the
        graph returned should it differ from what was streamed.

        Args:
            reply: The text or the message the graph returned.
        """
        if isinstance(reply, str):
            reply = AIMessage(content=reply, id=self._latest_section_source)
        return self._saved_replies(written_ai_messages(reply))

    def _saved_replies(self, messages: list[AIMessage]) -> list[A2AAgentEvent]:
        if not messages:
            return []
        for message in messages:
            self._pending_messages.pop(message.id, None)
        runs = {self._callback_runs[m.id] for m in messages if m.id in self._callback_runs}
        if self._pending_writes or (self._pending_messages and not runs):
            # A serialized write may have no callback ID. Resolve outstanding callbacks
            # at the step boundary, when every parallel node has had a chance to claim its own.
            self._pending_writes.append(messages)
            return []
        events = self.flush_graph_messages(runs) if runs else []
        return events + self._record_write(messages)

    def _record_write(self, messages: list[AIMessage]) -> list[A2AAgentEvent]:
        events = []
        automatic = []
        following_ids = []
        for message in messages:
            explicit = self._explicit_messages.get(message.id)
            if explicit is None:
                automatic.append(message)
            else:
                if automatic:
                    following_ids.append(message.id)
                events.extend(self._saved_explicit_reply(message, explicit))
        events.extend(self._state_replies.write(automatic, self._streamed_ids(), tuple(following_ids)))
        return events

    def _saved_explicit_reply(self, message: AIMessage, explicit: MessageCustomEvent) -> list[A2AAgentEvent]:
        """Preserve an explicit delivery's public ID, routing and metadata when its contents are edited."""
        parts = LcToA2AConverter.from_message(message)
        if not parts:
            return []
        routing, metadata = self._stream_delivery.get(message.id, (explicit.routing, explicit.metadata))
        reply = self._agent_message(parts, message_id=message.id, role=Role.ROLE_AGENT,
                                    routing=routing, metadata=agent_metadata(metadata) or None)
        if self._recorded_replies.get(message.id) == reply:
            return []
        self._recorded_replies[message.id] = reply
        return [StateMessage(reply)]

    def close_stream(self) -> list[A2AAgentEvent]:
        """End a section of the streamed answer the run left open.

        A stream still waiting behind one that never ended goes out first,
        each as its own section.
        """
        events = self.flush_graph_messages() + self._close_section()
        while self._waiting:
            events.extend(self._replay_next_waiting())
            events.extend(self._close_section())
        return events

    def call_failed(self, message_id: str, chunks: int) -> None:
        """Note that the model call streaming under ``message_id`` failed after it sent ``chunks`` chunks.

        A call that fails never sends the chunk that marks its end
        (``chunk_position="last"``), and its stream would hold every other
        one to the end of the run. The failure is reported from the call's
        callbacks, which can run before the graph's "messages" stream has
        carried all of the call's chunks here, so its stream ends once that
        many of them arrived.
        """
        self._failed_calls[message_id] = chunks

    def same_call(self, message_ids: Collection[str]) -> None:
        """Note that ``message_ids`` are the ids one model call's chunks and finished message carried.

        Reported from the call's callbacks when it ends, before the node
        that made the call writes the finished message: that message, under
        whichever of the ids, closes the call's stream and is not sent again.
        """
        ids = frozenset(message_ids)
        if len(ids) > 1:
            for message_id in ids:
                self._call_ids[message_id] = ids

    def _stream_key(self, message_id: str) -> str:
        """The id the stream of ``message_id``'s model call went out under, or ``message_id`` itself."""
        if message_id in self._stream_delivery:
            return message_id
        for other in self._call_ids.get(message_id, ()):
            if other in self._stream_delivery or other in self._waiting:
                return other
        return message_id

    def _streamed_ids(self) -> set[str]:
        """The ids of the messages whose text went out in a stream, with every id of their model calls."""
        streamed = set(self._stream_delivery)
        streamed.update(
            message_id for message_id, ids in self._call_ids.items() if not ids.isdisjoint(self._stream_delivery)
        )
        return streamed

    def _held(self) -> bool:
        """Whether a stream is live and has not ended, so that another has to wait.

        A model call that failed has ended once every chunk it sent arrived.
        """
        if self._live is None or self._live_done:
            return False
        sent = self._failed_calls.get(self._live)
        return sent is None or self._chunks_seen.get(self._live, 0) < sent

    def _release_waiting(self) -> list[A2AAgentEvent]:
        """Let the next waiting streams out once the live one has ended.

        A stream that ended while it waited goes out whole and gives way to
        the one after it; one that is still running becomes the live stream.
        """
        events: list[A2AAgentEvent] = []
        while self._waiting and not self._held():
            if self._live is not None and self._live != THREAD_STREAM:
                # The call's own closing message, should LangGraph send one
                # later, is the answer its section already carried.
                self._section_closer_ids.add(self._live)
            events.extend(self._close_section())
            events.extend(self._replay_next_waiting())
        return events

    def _replay_next_waiting(self) -> list[A2AAgentEvent]:
        """Convert what the stream that waited longest sent, as if it arrived now."""
        key = next(iter(self._waiting))
        events: list[A2AAgentEvent] = []
        for item in self._waiting.pop(key):
            if key == THREAD_STREAM:
                events.extend(self._convert_node_event_in_turn(item))
            else:
                events.extend(self._convert_graph_message(item))
        return events

    def _convert_graph_message(self, message: Any) -> list[A2AAgentEvent]:
        """Convert a message from the graph's "messages" stream.

        That stream carries every message a node produced: model output, and
        also the ToolMessage a tool node returns, a HumanMessage a node
        appends, and so on. Only AI messages are the agent speaking; the
        others are the conversation's bookkeeping and are not sent. An AI
        message with nothing to show - a model turn that only calls a tool -
        produces no event either.

        The chunks of a model call are a section of ``aion:stream-delta``.
        Every call to a model streams under its own message id, and LangGraph
        does not repeat the finished message once its chunks went out. So a
        chunk under a new id, after the last chunk of the call before it, is
        where the next model call starts: the earlier section ends, and the
        new call opens a new one. A chunk under a new id while the live
        stream has not ended is a call running beside it: it waits its turn
        (see the class docstring). A chunk with nothing to show - a chunk of
        a call that only calls a tool, the content-less first chunk of the
        OpenAI Responses API - does not start a stream. A finished message
        under the open section's id, or under another id of the same call
        (``same_call``), is that call's own closing message: it ends the
        section, and its text, which the chunks carried already, is not sent
        again. A finished message of a call that did not stream is a message.

        ``Thread.reply()`` with an async iterator streams its chunks through
        the "custom" stream and ends the section with the whole message. A
        node that returns that message into the graph's state gets it sent
        once more here, as LangGraph does with every message a node returns;
        a message that already ended a section produces no event. A finished
        message of a call that did not stream, arriving while a stream is
        live, is a message beside it and leaves the section alone.
        """
        if not isinstance(message, AIMessage):
            return []
        is_chunk = isinstance(message, AIMessageChunk)
        has_content = bool(LcToA2AConverter.from_message(message))
        if is_chunk and message.id:
            self._graph_call_ids.add(message.id)
            if message.id not in self._stream_delivery and has_content:
                self._stream_delivery[message.id] = (None, None)
        key = message.id or ""
        if not is_chunk:
            key = self._stream_key(key)
            if key in self._section_closer_ids:
                return []

        if key in self._waiting:
            self._waiting[key].append(message)
            return []

        if is_chunk:
            if self._live == key:
                return self._convert_live_chunk(message)
            if not has_content:
                return []
            if self._held():
                self._waiting[key] = [message]
                return []
            events = self._close_section()
            self._live = key
            return events + self._convert_live_chunk(message)

        if self._live == THREAD_STREAM and key in self._thread_chunk_ids:
            self._thread_chunk_ids.clear()
            routing, _ = self._stream_delivery[key]
            return self._close_section_with(message, routing=routing)
        if self._live == key:
            return self._close_section_with(message)
        if self._held():
            return self._convert_full_message(message)
        events = self._close_section() if self._live is not None else []
        return events + self._convert_full_message(message)

    def _convert_live_chunk(self, message: AIMessageChunk) -> list[A2AAgentEvent]:
        """Send a chunk of the live model call, and note when it is the call's last."""
        events = self._convert_streaming_chunk(message)
        if getattr(message, "chunk_position", None) == "last":
            self._live_done = True
        return events

    def _convert_message(
            self,
            message: AIMessage | AIMessageChunk,
            metadata: dict | None = None,
            routing: MessageActionPayload | None = None,
    ) -> list[A2AAgentEvent]:
        """Convert an AIMessage or AIMessageChunk the thread or a node emitted to A2A events."""
        if isinstance(message, AIMessageChunk):
            return self._convert_streaming_chunk(message, metadata=metadata, routing=routing)
        if self._section_open:
            return self._close_section_with(message, routing=routing)
        return self._convert_full_message(message, metadata=metadata)

    def _convert_streaming_chunk(
            self,
            message: AIMessageChunk,
            metadata: dict | None = None,
            routing: MessageActionPayload | None = None,
    ) -> list[A2AAgentEvent]:
        """Emit a chunk of ``aion:stream-delta`` for a single AIMessageChunk.

        The first chunk of a section starts the artifact over (append=False);
        the rest extend it. A routing target goes out on the section's first
        chunk only. langchain-core marks a model call's last chunk with
        ``chunk_position="last"``: a last chunk with content ends the section
        with ``lastChunk`` set, and an empty one - the usual end of a
        langchain-core stream - is the section's end mark. Any other chunk
        without content produces no event.
        """
        is_last = getattr(message, "chunk_position", None) == "last"
        parts = LcToA2AConverter.from_message(message)
        if not parts:
            if is_last and self._section_open and not self._section_ended:
                self._section_ended = True
                return [stream_delta_end(task_id=self._task_id, context_id=self._context_id)]
            return []

        append = self._section_open
        if not append:
            self._latest_section_source = message.id
        self._section_open = True
        self._section_ended = is_last
        return [stream_delta_chunk(
            task_id=self._task_id,
            context_id=self._context_id,
            parts=parts,
            append=append,
            last_chunk=is_last,
            metadata=agent_metadata(metadata) or None,
            routing=None if append else routing,
        )]

    def _close_section(self) -> list[A2AAgentEvent]:
        """End the open section of ``aion:stream-delta``, if one is open.

        A section whose last chunk did not say so gets the end mark
        (``stream_delta_end``); its text is not sent again. The section of a
        model call that failed gets none: the next section replaces it.
        """
        failed = self._live in self._failed_calls
        self._live = None
        self._live_done = False
        if not self._section_open:
            return []
        owes_end = not self._section_ended and not failed
        self._section_open = False
        self._section_ended = False
        if not owes_end:
            return []
        return [stream_delta_end(task_id=self._task_id, context_id=self._context_id)]

    def _close_section_with(
            self, message: AIMessage, routing: MessageActionPayload | None = None
    ) -> list[A2AAgentEvent]:
        """End the open section with the message that closes it.

        The message's text is the section's text, which its chunks carried
        already; anything else it carries, a file say, goes out as a message,
        where the message's routing target says when it has one.
        """
        events = self._close_section()
        if message.id:
            self._section_closer_ids.add(message.id)
        parts = LcToA2AConverter.from_message(message)
        rest = [part for part in parts if part.WhichOneof("content") != "text"]
        if rest:
            events.extend(self._message_event(
                rest, message_id=message.id, role=self._detect_role(message), routing=routing
            ))
        return events

    def _convert_full_message(self, message: AIMessage, metadata: dict | None = None) -> list[A2AAgentEvent]:
        """Convert a complete (non-streaming) LangGraph message to A2A events.

        All content parts (text, file, etc.) are grouped into a single
        TaskStatusUpdateEvent (state=working). Artifacts must be emitted
        explicitly via ArtifactCustomEvent — no automatic promotion of
        FilePart to TaskArtifactUpdateEvent.

        To send a card, pass a Card instance to Thread.post() instead of a
        plain JSX string — plain strings are always treated as regular text.
        """
        a2a_parts = LcToA2AConverter.from_message(message)
        if not a2a_parts:
            return []
        return self._message_event(
            a2a_parts,
            message_id=message.id,
            role=self._detect_role(message),
            metadata=agent_metadata(metadata) or None,
        )

    def _agent_message(
            self,
            parts: list[Part],
            *,
            message_id: str | None,
            role: Role,
            metadata: dict | None = None,
            routing: MessageActionPayload | None = None,
    ) -> Message:
        """A message of the agent's, with its routing target beside its content when it has one."""
        return Message(
            context_id=self._context_id,
            task_id=self._task_id,
            message_id=message_id or str(uuid.uuid4()),
            role=role,
            parts=[*parts, routing.to_part()] if routing is not None else parts,
            extensions=[MESSAGING_EXTENSION_URI_V1] if routing is not None else None,
            metadata=metadata,
        )

    def _message_event(
            self, parts: list[Part], *, message_id: str | None, role: Role,
            metadata: dict | None = None, routing: MessageActionPayload | None = None,
    ) -> list[A2AAgentEvent]:
        message = self._agent_message(parts, message_id=message_id, role=role, metadata=metadata, routing=routing)
        return [TaskStatusUpdateEvent(
            task_id=self._task_id,
            context_id=self._context_id,
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING, message=message),
        )]

    def _convert_card(
            self,
            card: Card,
            message_id: str | None = None,
            routing: MessageActionPayload | None = None,
            metadata: dict | None = None,
    ) -> list[A2AAgentEvent]:
        """Emit a card as a TaskStatusUpdateEvent with the CARDS_EXTENSION_URI_V1 extension."""
        parts = [build_card_a2a_part(card)]
        extensions = [CARDS_EXTENSION_URI_V1]
        if routing is not None:
            parts.append(routing.to_part())
            extensions.append(MESSAGING_EXTENSION_URI_V1)
        user_meta = agent_metadata(metadata) or None
        msg = Message(
            context_id=self._context_id,
            task_id=self._task_id,
            message_id=message_id or str(uuid.uuid4()),
            role=Role.ROLE_AGENT,
            parts=parts,
            extensions=extensions,
            metadata=user_meta,
        )
        return [TaskStatusUpdateEvent(
            task_id=self._task_id,
            context_id=self._context_id,
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING, message=msg),
        )]

    def _convert_custom(self, event_data: SupportedCustomEvents) -> list[A2AAgentEvent]:
        """Dispatch a typed custom event to the appropriate handler.

        Supports ArtifactCustomEvent (raw artifact passthrough),
        CardCustomEvent (card message), MessageCustomEvent (message or chunk
        of the streamed answer), ReactionCustomEvent (reaction action) and
        ThinkingCustomEvent (one thought). Unknown types are logged and
        silently dropped.

        A node emits after the model call it made has ended, so any event
        but a thought or a reaction first ends the section that call was
        streaming. An event that arrives while a stream is still running
        comes from a node beside it: a message, card or artifact goes out at
        once and leaves the section alone, and a ``Thread.reply()`` stream
        waits its turn, with everything the thread emits after it, so that
        the thread's own order holds.

        A node that emits the chunks of a model call LangGraph streams, or the
        message the call returned, sends a copy of that call; see
        ``_convert_copy_of_graph_call``.
        """
        if isinstance(event_data, ThinkingCustomEvent):
            return self._convert_thinking(event_data)

        if isinstance(event_data, ReactionCustomEvent):
            return self._convert_reaction(event_data)

        if isinstance(event_data, MessageCustomEvent):
            message = event_data.message
            if isinstance(message, AIMessageChunk):
                if (message.id not in self._graph_call_ids and message.id not in self._thread_chunk_ids
                        and LcToA2AConverter.from_message(message)):
                    self._thread_chunk_ids.add(message.id)
                    if message.id:
                        self._stream_delivery[message.id] = (event_data.routing, event_data.metadata)
            else:
                if message.id:
                    self._explicit_messages[message.id] = event_data
                if message.id and (self._thread_chunk_ids or message.id in self._stream_delivery):
                    routing, metadata = self._stream_delivery.get(message.id, (None, None))
                    self._stream_delivery[message.id] = (
                        event_data.routing or routing,
                        event_data.metadata if event_data.metadata is not None else metadata,
                    )
                self._thread_chunk_ids.clear()
            if message.id in self._graph_call_ids:
                return self._convert_copy_of_graph_call(event_data)

        if THREAD_STREAM in self._waiting:
            self._waiting[THREAD_STREAM].append(event_data)
            return []
        return self._convert_node_event_in_turn(event_data)

    def _convert_copy_of_graph_call(self, event: MessageCustomEvent) -> list[A2AAgentEvent]:
        """A message a node emitted under the id of a model call the graph's stream carries.

        LangGraph sends the call's chunks before the node gets them, so the
        node's copy comes second and the call is already going out: a chunk
        produces no event, and the whole message ends the call's section, as
        the call's own closing message does. Its text is not sent again; what
        else it carries, a file say, goes out as a message with the routing
        target the node gave. The node's metadata, and its routing target for
        the chunks, stay with the copy.
        """
        message = event.message
        if isinstance(message, AIMessageChunk):
            return []
        key = self._stream_key(message.id)
        if key in self._waiting:
            self._waiting[key].append(message)
            return []
        if self._live == key:
            return self._close_section_with(message, routing=event.routing)
        if key in self._section_closer_ids:
            return []
        self._section_closer_ids.add(message.id)
        rest = [part for part in LcToA2AConverter.from_message(message) if part.WhichOneof("content") != "text"]
        if not rest:
            return []
        return self._message_event(rest, message_id=message.id, role=self._detect_role(message), routing=event.routing)

    def _convert_node_event_in_turn(self, event_data: SupportedCustomEvents) -> list[A2AAgentEvent]:
        """Convert a node's event, given which stream is live."""
        is_message = isinstance(event_data, MessageCustomEvent)
        is_chunk = is_message and isinstance(event_data.message, AIMessageChunk)

        if self._live == THREAD_STREAM:
            events = self._convert_node_event(event_data)
            if is_message and not is_chunk:
                # The whole message ends the thread's stream, with or
                # without a section its chunks opened.
                self._live = None
                self._live_done = False
            return events

        if is_chunk:
            if self._held():
                self._waiting[THREAD_STREAM] = [event_data]
                return []
            events = self._close_section() if self._live is not None else []
            self._live = THREAD_STREAM
            return events + self._convert_node_event(event_data)

        if self._held():
            if is_message:
                return self._convert_whole_message(event_data)
            return self._convert_node_event(event_data)

        events = self._close_section() if self._live is not None else []
        events.extend(self._convert_node_event(event_data))
        return events

    def _convert_whole_message(self, event: MessageCustomEvent) -> list[A2AAgentEvent]:
        """A message a node emitted that belongs to no section: a reply, routed when it names a target."""
        if event.routing is not None:
            return self._convert_routed_message(event.message, event.routing, metadata=event.metadata)
        return self._convert_full_message(event.message, metadata=event.metadata)

    def _convert_node_event(self, event_data: SupportedCustomEvents) -> list[A2AAgentEvent]:
        if isinstance(event_data, ArtifactCustomEvent):
            # A routing target travels in the artifact, as a data part beside
            # its content, the way a message carries one.
            artifact = event_data.artifact
            if event_data.routing is not None:
                artifact = event_data.routing.route(artifact)
            return [TaskArtifactUpdateEvent(
                task_id=self._task_id,
                context_id=self._context_id,
                artifact=artifact,
                append=event_data.append,
                last_chunk=event_data.is_last_chunk,
                metadata=agent_metadata(event_data.metadata) or None,
            )]

        if isinstance(event_data, CardCustomEvent):
            return self._convert_card(event_data.card, routing=event_data.routing, metadata=event_data.metadata)

        if isinstance(event_data, MessageCustomEvent):
            if event_data.routing is not None:
                return self._convert_message_with_routing(event_data.message, event_data.routing,
                                                          metadata=event_data.metadata)
            return self._convert_message(event_data.message, metadata=event_data.metadata)

        logger.warning(f"Ignoring unknown custom event type: {type(event_data)}")
        return []

    def _convert_message_with_routing(
            self,
            message: AIMessage,
            routing: MessageActionPayload,
            metadata: dict | None = None,
    ) -> list[A2AAgentEvent]:
        """Convert a message with explicit routing target to an A2A event.

        Produces a TaskStatusUpdateEvent whose message contains both the content
        parts from the AIMessage and a DataPart carrying the MessageActionPayload
        so the distribution knows where to deliver the message.

        To send a routed card, pass a Card instance to Thread.reply() instead
        of a plain JSX string — plain strings are always treated as regular text.

        A chunk is a chunk of the streamed answer, and a message that closes
        an open section ends it: the streamed text is the answer, not a
        message, and the section carries the target instead.
        """
        if isinstance(message, AIMessageChunk) or self._section_open:
            return self._convert_message(message, metadata=metadata, routing=routing)
        return self._convert_routed_message(message, routing, metadata=metadata)

    def _convert_routed_message(
            self,
            message: AIMessage,
            routing: MessageActionPayload,
            metadata: dict | None = None,
    ) -> list[A2AAgentEvent]:
        """A whole message with its routing target beside its content."""
        a2a_parts = LcToA2AConverter.from_message(message)
        if not a2a_parts:
            return []
        return self._message_event(
            a2a_parts,
            message_id=message.id,
            role=Role.ROLE_AGENT,
            metadata=agent_metadata(metadata) or None,
            routing=routing,
        )

    def _convert_thinking(self, event: ThinkingCustomEvent) -> list[A2AAgentEvent]:
        """Carry a thought as one more part of ``aion:thinking-delta``."""
        if not event.text:
            return []
        return [thinking_delta(
            task_id=self._task_id,
            context_id=self._context_id,
            text=event.text,
            metadata=agent_metadata(event.metadata) or None,
        )]

    def _convert_reaction(self, event: ReactionCustomEvent) -> list[A2AAgentEvent]:
        """Convert a ReactionCustomEvent to an A2A event.

        Produces a TaskArtifactUpdateEvent with the reserved artifact_id
        ``aion:reaction``, which carries the ReactionActionPayload to the
        distribution. The task keeps the latest reaction; it is not a result.
        """
        proto_value = struct_pb2.Value()
        json_format.ParseDict(event.payload.model_dump(by_alias=True, exclude_none=True), proto_value)
        return [TaskArtifactUpdateEvent(
            task_id=self._task_id,
            context_id=self._context_id,
            metadata={MESSAGING_EXTENSION_URI_V1: {"schema": REACTION_ACTION_PAYLOAD_SCHEMA_V1}},
            artifact=Artifact(
                artifact_id=ArtifactId.REACTION.value,
                name=ArtifactName.REACTION.value,
                parts=[Part(data=proto_value)],
            ),
            append=False,
            last_chunk=True,
        )]

    def convert_interrupt(self, interrupts: Sequence[Interrupt]) -> TaskStatusUpdateEvent:
        """Produce an input_required status event from the graph's pending interrupts.

        Asks the first interrupt: its value is the question, and its id goes
        with it as ``interruptId`` in the message's metadata. Several
        interrupts waiting at once are asked one per turn; an answer that
        names an ``interruptId`` resumes that one (``LangGraphExecutor.resume``).

        The message's text part is the question as text
        (``_interrupt_prompt``). A value that is not a plain string - a dict,
        say, or ``HumanInTheLoopMiddleware``'s request - follows it whole as
        a data part, so the client sees what the graph asks about. The JSON
        Schema of the answer goes under ``responseSchema`` in the metadata
        when there is one (``_response_schema``).

        Args:
            interrupts: The interrupts that wait for an answer, in LangGraph's
                order (``pending_interrupts``).
        """
        message: Optional[Message] = None
        interrupt_id: Optional[str] = None

        if interrupts:
            interrupt = interrupts[0]
            interrupt_id = interrupt.id
            message = Message(
                context_id=self._context_id,
                task_id=self._task_id,
                message_id=str(uuid.uuid4()),
                role=Role.ROLE_AGENT,
                parts=[Part(text=self._interrupt_prompt(interrupt.value)), *self._interrupt_data(interrupt.value)],
                metadata=question_metadata(interrupt_id, self._response_schema(interrupt)),
            )

        logger.info(
            f"Interrupted (requires input), "
            f"interrupts_count={len(interrupts)}, "
            f"interrupt_id={interrupt_id or 'N/A'}"
        )

        return TaskStatusUpdateEvent(
            task_id=self._task_id,
            context_id=self._context_id,
            status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED, message=message),
        )

    @staticmethod
    def _response_schema(interrupt: Interrupt) -> Optional[dict[str, Any]]:
        """The JSON Schema of the answer an interrupt waits for, or None when nothing states one.

        The schema the graph gave ``interrupt(value, response_schema=...)``,
        which LangGraph keeps as JSON Schema whatever form it was given in -
        ``HumanInTheLoopMiddleware`` in its ``per_call`` mode gives one too.
        LangGraph releases before ``response_schema`` have none. Without one,
        a ``HumanInTheLoopMiddleware`` question in the default batched mode
        has the schema of its ``{"decisions": [...]}`` answer
        (``hitl.response_schema``).
        """
        schema = getattr(interrupt, "response_schema", None)
        if schema is not None:
            return schema
        return hitl.response_schema(interrupt.value)

    @staticmethod
    def _interrupt_prompt(value: Any) -> str:
        """The question the client sees for an ``interrupt()`` value.

        A string is the question itself. A dict names it under ``"prompt"``.
        Any other value - or a dict without a prompt - asks generically.
        """
        if isinstance(value, str):
            return value
        if isinstance(value, dict) and value.get("prompt"):
            return value["prompt"]
        return "Agent requires input"

    @staticmethod
    def _interrupt_data(value: Any) -> list[Part]:
        """The data part that carries an ``interrupt()`` value whole, or none.

        A string is the question itself and ``None`` asks nothing, so neither
        gets one. Any other value goes as JSON, as Pydantic dumps it, with NaN
        and infinity as ``null``; a value with no JSON form leaves the
        question as text alone, with a warning.
        """
        if value is None or isinstance(value, str):
            return []
        try:
            data = struct_pb2.Value()
            json_format.ParseDict(to_jsonable_python(value, inf_nan_mode="null"), data)
        except (ValueError, TypeError, json_format.Error):
            logger.warning(
                "The interrupt's value (%s) has no JSON form; the question goes out as text alone",
                type(value).__name__,
            )
            return []
        return [Part(data=data)]

    def convert_breakpoint(self, nodes: Sequence[str]) -> TaskStatusUpdateEvent:
        """Produce an input_required status event for a graph stopped at a static breakpoint.

        A graph compiled with ``interrupt_before`` or ``interrupt_after``
        stops before the nodes it runs next, with no ``interrupt()`` to ask
        anything, and LangGraph goes on when it is invoked again with no
        input. The question says so: its text names the nodes, a data part
        carries them as ``{"next": [...]}``, as LangGraph's state snapshot
        names them, and any message continues the graph
        (``LangGraphExecutor.resume``). It has no ``interruptId`` and no
        ``responseSchema``: there is no interrupt to name, and the reply's
        content does not reach the graph.

        Args:
            nodes: The nodes the graph runs next (``StateSnapshot.next``).
        """
        names = ", ".join(nodes)
        data = struct_pb2.Value()
        json_format.ParseDict({"next": list(nodes)}, data)
        logger.info(f"Stopped at a breakpoint (requires input), next={names}")
        return TaskStatusUpdateEvent(
            task_id=self._task_id,
            context_id=self._context_id,
            status=TaskStatus(
                state=TaskState.TASK_STATE_INPUT_REQUIRED,
                message=Message(
                    context_id=self._context_id,
                    task_id=self._task_id,
                    message_id=str(uuid.uuid4()),
                    role=Role.ROLE_AGENT,
                    parts=[Part(text=f"Paused before {names}. Send any message to continue."), Part(data=data)],
                ),
            ),
        )

    def convert_complete(self) -> TaskStatusUpdateEvent:
        """Produce a final TaskStatusUpdateEvent with state=completed.

        Called after the LangGraph graph finishes without error or interrupt.
        """
        return TaskStatusUpdateEvent(
            task_id=self._task_id,
            context_id=self._context_id,
            status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
        )

    @staticmethod
    def _detect_role(message: LangChainAgentMessage) -> Role:
        """Map a LangChain message type to an A2A Role.

        AIMessage and AIMessageChunk map to ROLE_AGENT;
        HumanMessage maps to ROLE_USER. Defaults to ROLE_AGENT for unknown types.
        """
        if isinstance(message, HumanMessage):
            return Role.ROLE_USER
        return Role.ROLE_AGENT
