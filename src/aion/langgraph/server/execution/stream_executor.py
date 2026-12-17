"""Per-call stream executor for LangGraph astream."""

import logging
import warnings
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Optional
from uuid import UUID

from a2a.types import TaskArtifactUpdateEvent, TaskStatusUpdateEvent
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.runnables.config import merge_configs
from langgraph.constants import END
from aion.server.agent.adapters.history import StateMessage

from .event_converter import LangGraphA2AConverter
from .event_preprocessor import LangGraphEventPreprocessor

logger = logging.getLogger(__name__)

AgentEvent = TaskStatusUpdateEvent | TaskArtifactUpdateEvent | StateMessage

STREAM_MODES = ["values", "messages", "custom", "updates"]
"""What the graph of an agent that streams its answer is streamed with."""

WHOLE_STREAM_MODES = ["values", "custom", "updates"]
"""What the graph of an agent that does not stream its answer is streamed with
(``capabilities.streaming: false``): without LangGraph's "messages" stream,
whose handler is what makes a model stream its answer."""

OUTBOX_KEY = "a2a_outbox"

STRUCTURED_RESPONSE_KEY = "structured_response"

INTERRUPT_KEY = "__interrupt__"
"""The update under which LangGraph reports what the graph stopped on: its interrupts, or none at a breakpoint."""

STATE_KEYS = ("messages", OUTBOX_KEY, STRUCTURED_RESPONSE_KEY)
"""Keys of a returned dict that the server reads as a node's write to the graph's state."""


def entrypoint_node(graph: Any) -> Optional[str]:
    """The name of the node a Functional API ``@entrypoint`` runs as, or None for any other graph.

    ``@entrypoint`` builds a ``Pregel`` of one node whose output is the
    single channel ``__end__``: the value the function returns. A
    ``StateGraph`` outputs a list of state keys.
    """
    nodes = getattr(graph, "nodes", None)
    if getattr(graph, "output_channels", None) != END or not isinstance(nodes, dict) or len(nodes) != 1:
        return None
    return next(iter(nodes))


def _internal_call_marker() -> Optional[tuple[str, Any]]:
    """The metadata entry langchain puts on a model call a middleware makes for itself, or None.

    ``SummarizationMiddleware``, ``LLMToolSelectorMiddleware`` and
    ``LLMToolEmulator`` call the model with it, and so may any middleware
    through ``internal_call_metadata()``; its value is a token of the process,
    so the user cannot set it. langchain before 1.3.15 marks no call.

    From langchain 1.7 these middlewares also tag the call with LangGraph's
    ``TAG_NOSTREAM``, so LangGraph keeps it out of the "messages" stream before
    the server sees it, and ``internal_call_metadata()`` is deprecated. The
    marker still recognizes a call that carries only the metadata, from a
    middleware that uses the deprecated helper. Reading the token through that
    helper would print langchain's deprecation warning wherever the server is
    imported, the output of every ``aion`` command included, so the warning is
    suppressed for this one read. Once langchain drops the module, the import
    fails and no call is marked.
    """
    try:
        from langchain.agents.middleware.internal_call_transformer import (
            INTERNAL_CALL_METADATA_KEY,
            internal_call_metadata,
        )
    except ImportError:
        return None
    with warnings.catch_warnings():
        # LangChainDeprecationWarning is a DeprecationWarning.
        warnings.simplefilter("ignore", DeprecationWarning)
        metadata = internal_call_metadata()
    return INTERNAL_CALL_METADATA_KEY, metadata[INTERNAL_CALL_METADATA_KEY]


_INTERNAL_CALL = _internal_call_marker()


def is_internal_call(metadata: Any) -> bool:
    """Whether a "messages" event comes from a model call a middleware made for itself, not from the agent's answer."""
    if _INTERNAL_CALL is None or not isinstance(metadata, dict):
        return False
    key, token = _INTERNAL_CALL
    return metadata.get(key) == token


class _ModelCalls(BaseCallbackHandler):
    """Tells the converter which message ids a model call used, and which call failed after it streamed chunks.

    langchain-core ends a model call's stream with a chunk marked
    ``chunk_position="last"`` only when the call succeeds; a call that fails
    partway - one a retry or a fallback then makes again - just stops. This
    handler counts the chunks each call sends, under each message id, as
    LangGraph's "messages" stream gets them, and reports the counts when the
    call fails (``LangGraphA2AConverter.call_failed``).

    A call can stream under more than one message id (the OpenAI Responses
    API does); when it ends, the handler reports every id its chunks and its
    finished message carried as one call (``LangGraphA2AConverter.same_call``).
    It runs inline, as the handler of that stream does.
    """

    run_inline = True

    def __init__(self, converter: LangGraphA2AConverter):
        self._converter = converter
        self._streamed: dict[UUID, dict[str, int]] = {}

    def on_llm_new_token(self, token: str, *, chunk: Any = None, run_id: UUID, **kwargs: Any) -> None:
        message = getattr(chunk, "message", None)
        if isinstance(message, AIMessageChunk) and message.id:
            sent = self._streamed.setdefault(run_id, {})
            sent[message.id] = sent.get(message.id, 0) + 1

    def on_llm_end(self, response: Any, *, run_id: UUID, **kwargs: Any) -> None:
        ids = set(self._streamed.pop(run_id, {}))
        for generations in getattr(response, "generations", None) or ():
            for generation in generations:
                message_id = getattr(getattr(generation, "message", None), "id", None)
                if message_id:
                    ids.add(message_id)
        self._converter.same_call(ids)

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        for message_id, chunks in self._streamed.pop(run_id, {}).items():
            self._converter.call_failed(message_id, chunks)


@dataclass(frozen=True)
class StreamResult:
    """Accumulated state after one stream cycle.

    Both values are the last a node of the graph wrote during this cycle, or
    None when no node wrote one. They are taken from the cycle's own updates
    rather than from the graph state: the checkpoint keeps a channel's value
    across turns, and the next turn in the context would read it back.

    outbox — the `a2a_outbox` a node wrote.
    structured_response — the `structured_response` a node wrote: the
        object an agent built by `create_agent` with a `response_format`
        answers with, or the same key in a graph of the application's own;
        or the value a Functional API ``@entrypoint`` returned when it is
        neither text nor a message nor a dict of state keys.
    breakpoint — whether the cycle stopped at a static breakpoint
        (``interrupt_before``/``interrupt_after``): LangGraph reports that
        stop as an ``__interrupt__`` update with no interrupts in it.
    """

    outbox: Any = None
    structured_response: Any = None
    breakpoint: bool = False


class StreamExecutor:
    """Executes one astream cycle against a compiled LangGraph graph.

    Lifecycle: instantiate > iterate `execute()` > read `result`.
    Created fresh per stream/resume call. Does not know about response
    assembly or state persistence.

    The graph is streamed with its subgraphs: LangGraph reports what a node
    of a subgraph streams - the chunks of its model call, what it writes to
    the stream writer, which is how the Aion authoring calls deliver - under
    the subgraph's namespace, and leaves it out of a stream of the parent
    graph alone. Messages and custom events are converted whichever graph
    they come from. The outbox is the parent graph's: a subgraph's state
    reaches the parent as the update of the node that runs it, and so is
    the structured response.

    An agent that does not stream its answer runs without the "messages"
    stream (``WHOLE_STREAM_MODES``): its model calls answer whole, and a
    node's reply reaches the task from the node's write to ``messages``,
    as the graph's "updates" stream reports it.

    An agent that streams runs with a callback handler that reports each
    model call that failed partway to the converter: such a call's stream
    has no end of its own, and the call a retry or a fallback makes again
    streams under another message id.

    A Functional API ``@entrypoint`` answers with the value it returns,
    which its node's update carries as is (``_returned_value``): text or an
    ``AIMessage`` is the run's reply, a dict is read as a node's write to the
    state when it holds ``messages``, ``a2a_outbox`` or
    ``structured_response``, None adds nothing, and any other value is the
    run's structured response - the rule an ADK ``Workflow``'s output follows.
    """

    def __init__(
        self,
        compiled_graph: Any,
        converter: LangGraphA2AConverter,
        preprocessor: Optional[LangGraphEventPreprocessor] = None,
        streaming: bool = True,
    ):
        """
        Args:
            compiled_graph: The graph to run.
            converter: Reads the graph's events as A2A events.
            preprocessor: Sees each event before it is converted.
            streaming: Whether the agent streams its answer.
        """
        self._graph = compiled_graph
        self._converter = converter
        self._preprocessor = preprocessor
        self._stream_modes = STREAM_MODES if streaming else WHOLE_STREAM_MODES
        self._entrypoint = entrypoint_node(compiled_graph)
        self._outbox: Any = None
        self._structured_response: Any = None
        self._breakpoint = False

    @property
    def result(self) -> StreamResult:
        """Accumulated state. Valid after `execute()` iteration is complete."""
        return StreamResult(
            outbox=self._outbox,
            structured_response=self._structured_response,
            breakpoint=self._breakpoint,
        )

    async def execute(
        self,
        inputs: Any,
        config: dict[str, Any],
        runtime_context: Optional[Any] = None,
    ) -> AsyncIterator[AgentEvent]:
        """Run astream and yield A2A events directly.

        Tracks the outbox and the structured response nodes write as events
        pass through.

        Args:
            inputs: astream input — state dict or Command object (for resume).
            config: LangGraph config dict (thread_id, etc.).
            runtime_context: Optional AionContext passed to graph.astream() as runtime context.

        Yields:
            A2A AgentEvent objects.
        """
        kwargs = {}
        if runtime_context is not None:
            kwargs["context"] = runtime_context
        if "messages" in self._stream_modes:
            config = merge_configs(config, {"callbacks": [_ModelCalls(self._converter)]})

        stream = self._graph.astream(
            inputs, config, stream_mode=self._stream_modes, subgraphs=True, **kwargs
        )
        try:
            async for namespace, event_type, event_data in stream:
                if event_type == "messages":
                    event_data, metadata = event_data
                    # A summary of the history, the tools picked for the model, a
                    # tool's emulated result: langchain keeps these calls out of
                    # its own stream of the run's messages, and the server keeps
                    # them out of the answer.
                    if is_internal_call(metadata):
                        continue

                # An empty namespace is the graph itself; a subgraph's names the
                # nodes that lead to it.
                returned = None
                if event_type == "updates" and not namespace:
                    returned = self._returned_value(event_data)
                    if returned is None:
                        self._track_updates(event_data)

                if self._preprocessor:
                    self._preprocessor.process(event_type, event_data)

                if returned is not None:
                    for a2a_event in returned:
                        yield a2a_event
                    continue

                if namespace and event_type in ("updates", "values"):
                    continue
                if event_type == "messages" and isinstance(event_data, AIMessage) and event_data.id:
                    # Subgraph callbacks belong to the parent invocation that may return their result.
                    node_run = namespace[0] if namespace else metadata.get("langgraph_checkpoint_ns", "")
                    a2a_events = self._converter.graph_message(event_data, node_run)
                else:
                    a2a_events = self._converter.convert(event_type, event_data)
                for a2a_event in a2a_events:
                    yield a2a_event
        except Exception:
            for event in self._converter.flush_graph_messages():
                yield event
            raise

    def _returned_value(self, updates: Any) -> Optional[list[AgentEvent]]:
        """Read what an ``@entrypoint`` returned, or None when the update is to be read as a state write.

        Text and an ``AIMessage`` become the run's reply through the
        converter; any other value that is not None, and not a dict of state
        keys, becomes the structured response. Both give the events to send,
        which may be none.
        """
        if self._entrypoint is None or not isinstance(updates, dict) or self._entrypoint not in updates:
            return None
        value = updates[self._entrypoint]
        if isinstance(value, dict) and any(key in value for key in STATE_KEYS):
            return None
        if isinstance(value, (str, AIMessage)):
            return self._converter.returned_reply(value)
        if value is not None:
            self._structured_response = value
        return []

    def _track_updates(self, updates: Any) -> None:
        """Remember an `a2a_outbox` or a `structured_response` written by a node in this cycle, and a breakpoint.

        An "updates" event maps each node that just ran to what it wrote. A
        node writing None clears a value written earlier in the same cycle.
        The graph's stop is an update under ``__interrupt__``: the interrupts
        ``interrupt()`` raised, or none at a static breakpoint.
        """
        if not isinstance(updates, dict):
            return
        if INTERRUPT_KEY in updates:
            self._breakpoint = not updates[INTERRUPT_KEY]
        for written in updates.values():
            if not isinstance(written, dict):
                continue
            if OUTBOX_KEY in written:
                self._outbox = written[OUTBOX_KEY]
            if STRUCTURED_RESPONSE_KEY in written:
                self._structured_response = written[STRUCTURED_RESPONSE_KEY]
