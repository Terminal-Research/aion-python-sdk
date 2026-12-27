"""LangGraph executor — orchestrates stream, resume, and result handling."""
from __future__ import annotations
import logging
import sys
import time

from a2a.types import Message, Task, TaskArtifactUpdateEvent, TaskState, TaskStatusUpdateEvent
from aion.core.a2a import named_question_id, reply_of
from aion.core.config.models import AgentConfig
from aion.core.exceptions import TaskFailedError
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command, Interrupt, StateSnapshot

try:
    from langgraph.errors import is_invalid_resume
except ImportError:  # LangGraph before interrupt()'s response_schema validates no answer.
    def is_invalid_resume(error: BaseException) -> bool:
        """Whether LangGraph refused an answer to an interrupt; never, in releases that check none."""
        return False
from collections.abc import AsyncIterator
from typing import Any, Optional, TYPE_CHECKING

from aion.server.agent.adapters import (
    ExecutionConfig,
    AgentFrameworkExecutor,
    LegacyStateError,
)
from aion.server.agent.exceptions import ExecutionError, StateRetrievalError
from aion.server.agent.adapters.history import StateMessage
from aion.core.runtime.context.registry import AionRuntimeContextRegistry
from aion.server.a2a.utils import empty_input_warning, extract_input_preview
from .event_converter import LangGraphA2AConverter
from .event_preprocessor import LangGraphEventPreprocessor
from .result_handler import ExecutionResultHandler
from .stream_executor import StreamExecutor, StreamResult
from .transformer import LangGraphTransformer
from aion.langgraph.authoring.mcp._binding import _reject_pending
from .unfinished_calls import appends_messages, closing_results, unanswered_tool_calls

if TYPE_CHECKING:
    from a2a.server.agent_execution import RequestContext
    from aion.core.runtime import AionRuntimeContext

AgentEvent = TaskStatusUpdateEvent | TaskArtifactUpdateEvent | Task | Message | StateMessage

logger = logging.getLogger(__name__)

REFUSAL_REASON = "The model refused to answer: {refusal}"
"""The reason a task fails with when the model refused to give the structured answer a node asked for."""


def _failure_of(error: Exception, message: str) -> Exception:
    """The error a run that raised ``error`` ends with.

    A model that refuses to give the answer a node asked for by a schema
    (``with_structured_output`` on ``ChatOpenAI``) leaves the node with no
    answer to go on with: langchain-openai raises ``OpenAIRefusalError``
    with the model's words. The run cannot go on, but the agent did not
    crash, so the task fails with those words (:data:`REFUSAL_REASON`).
    Any other error is a failure of the run.

    Args:
        error: What the run raised.
        message: What failed, for the error of a failed run.
    """
    refusal = _model_refusal(error)
    if refusal is not None:
        return TaskFailedError(REFUSAL_REASON.format(refusal=refusal))
    return ExecutionError(f"{message}: {error}")


def _model_refusal(error: BaseException) -> Optional[str]:
    """The model's words when ``error``, or one of its causes, is langchain-openai's refusal; else None.

    Only a graph that loaded langchain-openai can raise its refusal, so the
    module is looked up rather than imported.
    """
    module = sys.modules.get("langchain_openai.chat_models.base")
    refusal_type = getattr(module, "OpenAIRefusalError", None)
    if refusal_type is None:
        return None
    seen: set[int] = set()
    current: Optional[BaseException] = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, refusal_type):
            return str(current)
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return None


class LangGraphExecutor(AgentFrameworkExecutor):
    """Orchestrator for LangGraph agent execution."""

    framework = "langgraph"

    def __init__(
            self,
            compiled_graph: Any,
            config: AgentConfig,
            result_handler: Optional[ExecutionResultHandler] = None,
    ):
        """
        Args:
            compiled_graph: A compiled LangGraph StateGraph (or CompiledGraph).
            config: Agent-level configuration (model params, tools, etc.).
            result_handler: Optional handler for post-stream result processing.
                Defaults to a plain ExecutionResultHandler.
        """
        self.compiled_graph = compiled_graph
        self.config = config
        self._result_handler = result_handler or ExecutionResultHandler()
        self._preprocessor = LangGraphEventPreprocessor()

    async def stream(
            self,
            context: "RequestContext",
            config: Optional[ExecutionConfig] = None,
    ) -> AsyncIterator[AgentEvent]:
        """Run the graph on the user's message and stream A2A events.

        A tool call an earlier turn of the context left without a result is
        answered with an error ahead of the message (``_close_unfinished_calls``).
        """
        context_id = context.context_id
        converter = LangGraphA2AConverter(
            task_id=context.task_id,
            context_id=context_id,
        )
        start = time.monotonic()
        try:
            # The input text itself stays on DEBUG: an INFO record travels to
            # logstash, and the user's own words are already kept in the task
            # store under this very context_id.
            logger.info(
                f"Starting LangGraph stream: context_id={context_id}"
                f"{empty_input_warning(context.message)}"
            )
            logger.debug(f"Input preview: {extract_input_preview(context.message)!r}")

            lg_inputs = LangGraphTransformer.generate_langgraph_inputs(context)
            lg_config = LangGraphTransformer.generate_langgraph_config(config)
            if lg_config:
                snapshot = await self.compiled_graph.aget_state(lg_config)
                if not snapshot.values and not snapshot.next:
                    await self._refuse_legacy_state(config)
                lg_inputs = self._close_unfinished_calls(lg_inputs, snapshot, context_id)

            runtime_context = await AionRuntimeContextRegistry.aget_current_context()
            stream_exec = self._stream_executor(converter)
            events_generator = stream_exec.execute(
                lg_inputs, lg_config,
                runtime_context=runtime_context
            )
            async for a2a_event in events_generator:
                yield a2a_event

            async for a2a_event in self._finalize(stream_exec.result, config, context, converter):
                yield a2a_event

            logger.info(f"LangGraph stream completed: context_id={context_id}, duration={time.monotonic() - start:.3f}s")

        except Exception as e:
            # The request executor decides what the task says and logs the
            # failure once; this adds only how long the run lasted.
            logger.debug(f"LangGraph stream failed after {time.monotonic() - start:.3f}s: {e}")
            raise _failure_of(e, "Failed to stream agent") from e

    async def resume(
            self,
            context: "RequestContext",
            config: ExecutionConfig,
    ) -> AsyncIterator[AgentEvent]:
        """Go on with a graph whose task waits for input, and stream A2A events.

        The message is the user's reply. A graph stopped on ``interrupt()``
        resumes with the answer (``resume_value``); one stopped at a static
        breakpoint (``interrupt_before``/``interrupt_after``) goes on with no
        input, as LangGraph documents it, and the message's content does not
        reach it. A task an outbox ``Task`` left waiting, with nothing in the
        graph to go on with, runs the message as a new turn.
        """
        if not config or not config.context_id:
            raise ValueError("context_id is required to resume execution")

        try:
            logger.info(f"Resuming execution for context: {config.context_id}")
            snapshot = await self._graph_state(config)
            pending = pending_interrupts(snapshot)

            at_breakpoint = not pending and bool(snapshot.next) and _waits_for_input(context)
            if not pending and not at_breakpoint:
                # The task waits without an interrupt - an outbox Task left it
                # waiting for input - or the message continues a task whose
                # graph is not stopped here at all, as one still running on
                # another server: the message is the next turn of it.
                logger.info(
                    f"Task waits without an interrupt; the message runs as a new turn: {config.context_id}"
                )
                user_input = context.get_user_input()
                if not user_input:
                    raise ValueError(
                        f"Execution {config.context_id} is not interrupted, "
                        "but no new inputs provided"
                    )
                async for a2a_event in self.stream(context, config):
                    yield a2a_event
                return

            converter = LangGraphA2AConverter(
                task_id=context.task_id,
                context_id=context.context_id,
            )
            answered: Optional[Interrupt] = None
            if not pending:
                # The graph stopped at a static breakpoint (interrupt_before or
                # interrupt_after) and goes on as LangGraph documents it, invoked
                # with no input: the message continues it, and its content does
                # not reach the graph.
                logger.info(f"Continuing the graph from its breakpoint before {', '.join(snapshot.next)}")
                graph_input: Any = None
            else:
                answered = _answered_interrupt(context, pending)
                if answered is None:
                    # The message answers an interrupt that no longer waits:
                    # LangGraph would drop the answer and stop on the same
                    # question, so the graph is not resumed and the question
                    # that waits is asked again.
                    logger.warning(
                        f"The message answers interrupt {named_question_id(context.message)!r}, which is not waiting; "
                        f"asking interrupt {pending[0].id!r} again"
                    )
                    yield converter.convert_interrupt(pending)
                    return
                # The answer goes by the interrupt's id even when one interrupt
                # waits: LangGraph takes a dict whose keys all look like
                # interrupt ids - an empty one among them - for a map of answers
                # by id, and would resume nothing with the user's {} as a plain
                # value.
                graph_input = Command(resume={answered.id: resume_value(context.message)})
            lg_config = LangGraphTransformer.generate_langgraph_config(config)

            if isinstance(snapshot.values, dict):
                calls = unanswered_tool_calls(snapshot.values.get("messages") or ())
                _reject_pending(call["id"] for call in calls)
            logger.debug(f"Resuming task")

            runtime_context = await AionRuntimeContextRegistry.aget_current_context()
            stream_exec = self._stream_executor(converter)
            events_generator = stream_exec.execute(
                graph_input, lg_config,
                runtime_context=runtime_context
            )
            try:
                async for a2a_event in events_generator:
                    yield a2a_event
            except Exception as error:
                if answered is None or not is_invalid_resume(error):
                    raise
                # The interrupt's response_schema refused the answer. LangGraph
                # saved nothing and the interrupt still waits, so the same
                # question is asked again.
                logger.warning(f"The graph refused the answer to interrupt {answered.id!r}; asking it again: {error}")
                yield converter.convert_interrupt([answered, *(i for i in pending if i.id != answered.id)])
                return

            async for a2a_event in self._finalize(stream_exec.result, config, context, converter):
                yield a2a_event

        except Exception as e:
            logger.debug(f"Failed to resume execution: {e}")
            raise _failure_of(e, "Failed to resume execution") from e

    @property
    def supports_state_deletion(self) -> bool:
        """Whether the graph's checkpointer can delete a thread.

        A graph without a checkpointer keeps no state. One compiled by the
        application with its own checkpointer can delete only if that
        checkpointer implements ``adelete_thread``; the base saver's raises.
        """
        checkpointer = getattr(self.compiled_graph, "checkpointer", None)
        if not isinstance(checkpointer, BaseCheckpointSaver):
            return True
        return type(checkpointer).adelete_thread is not BaseCheckpointSaver.adelete_thread

    async def delete_state(self, config: ExecutionConfig) -> None:
        """Delete the context's checkpoint thread, keyed as every execution of it was."""
        checkpointer = getattr(self.compiled_graph, "checkpointer", None)
        if not isinstance(checkpointer, BaseCheckpointSaver):
            return
        thread_id = config.require_state_scope().key_for(config.context_id)
        await checkpointer.adelete_thread(thread_id)

    async def _graph_state(self, config: ExecutionConfig) -> StateSnapshot:
        """Read the graph's state for this context under the caller's state scope.

        The snapshot is LangGraph's own: ``interrupts`` holds what the graph
        stopped on, empty once a run has finished. When the scoped thread is
        empty, state saved under the bare ``context_id`` is refused as in
        ``stream``.

        Raises:
            ValueError: The configuration names no ``context_id``.
            StateRetrievalError: The state could not be read, or the context
                holds state that predates scoped keys.
        """
        if not config or not config.context_id:
            raise ValueError("context_id is required to get state")

        try:
            lg_config = LangGraphTransformer.generate_langgraph_config(config)
            snapshot = await self.compiled_graph.aget_state(lg_config)
            if not snapshot.values and not snapshot.next:
                await self._refuse_legacy_state(config)
            return snapshot

        except Exception as e:
            logger.error(f"Failed to get state: {e}")
            raise StateRetrievalError(f"Failed to retrieve state: {e}") from e

    def _close_unfinished_calls(
            self,
            lg_inputs: dict[str, Any],
            snapshot: StateSnapshot,
            context_id: Optional[str],
    ) -> dict[str, Any]:
        """The turn's input, with an error result ahead of the user's message for each tool call left without one.

        An earlier turn of the context leaves a call without a result when it
        was cancelled while the tool ran or waited on ``interrupt()``, or when
        the tool raised; a model service refuses the conversation until the
        call has one (``unfinished_calls``). The results go into the graph's
        ``messages`` only when that field adds what the turn writes.
        """
        values = snapshot.values if isinstance(snapshot.values, dict) else {}
        messages = values.get("messages")
        if not isinstance(messages, list) or not appends_messages(self.compiled_graph):
            return lg_inputs
        results = closing_results(messages)
        if not results:
            return lg_inputs
        calls = ", ".join(f"{result.name} ({result.tool_call_id})" for result in results)
        logger.info(
            f"Answering {len(results)} tool call(s) an earlier turn left without a result: "
            f"context_id={context_id}, calls={calls}"
        )
        return {**lg_inputs, "messages": [*results, *lg_inputs.get("messages", [])]}

    async def _refuse_legacy_state(self, config: ExecutionConfig) -> None:
        """Refuse a context whose only state was saved under the context_id alone.

        Called once the caller's scoped key is known to hold nothing. State
        under the bare ``context_id`` was saved before keys carried agent and
        owner, so it cannot be attributed to this caller: reading it could
        show one user another's conversation, and starting afresh would drop
        a conversation without a word. Neither happens - the turn fails with
        ``LegacyStateError`` and that state is left untouched.
        """
        legacy_config = LangGraphTransformer.legacy_langgraph_config(config)
        if legacy_config is None:
            return
        legacy = await self.compiled_graph.aget_state(legacy_config)
        if legacy.values or legacy.next:
            raise LegacyStateError(
                f"context {config.context_id} has graph state that predates per-agent, "
                "per-owner state keys and cannot be attributed to this caller; it is "
                "left untouched until it is migrated or removed"
            )

    def _stream_executor(self, converter: LangGraphA2AConverter) -> StreamExecutor:
        """One run of the graph, streamed as the agent's ``capabilities.streaming`` says."""
        return StreamExecutor(
            self.compiled_graph,
            converter,
            self._preprocessor,
            streaming=self.config.capabilities.streaming,
        )

    async def _finalize(
            self,
            stream_result: StreamResult,
            config: Optional[ExecutionConfig],
            context: "RequestContext",
            converter: LangGraphA2AConverter,
    ) -> AsyncIterator[AgentEvent]:
        """Close a streaming section the run left open, then emit result events and the terminal complete or interrupt event."""
        for a2a_event in converter.close_stream():
            yield a2a_event

        snapshot = await self._graph_state(config)

        for a2a_event in self._result_handler.handle(
                stream_result, snapshot, context,
                task_id=context.task_id,
                context_id=context.context_id,
        ):
            yield a2a_event

        pending = pending_interrupts(snapshot)
        if pending:
            yield converter.convert_interrupt(pending)
        elif stream_result.breakpoint and snapshot.next:
            # The run stopped at a static breakpoint, which waits for the next
            # message to go on.
            yield converter.convert_breakpoint(snapshot.next)
        else:
            yield converter.convert_complete()


def resume_value(message: Optional[Message]) -> Any:
    """What ``interrupt()`` returns for the user's reply to its question.

    The reply is read by the rule every adapter follows
    (``aion.core.a2a.reply_of``): its data part's value when it has one,
    else the ``actionId`` of the card button it presses, else its text - so a
    graph reads the answer as LangGraph documents it, ``interrupt(...) ==
    "yes"`` or ``interrupt(...)["decisions"]``. Files sent with the reply do
    not change the value: they are the files of the turn's message, which the
    node reads as on any turn, through
    ``Thread.from_context(runtime.context).message.files``.
    """
    return reply_of(message).value



def _waits_for_input(context: "RequestContext") -> bool:
    """Whether the task the message continues waits for input: the only state a breakpoint is answered in.

    The graph's state alone does not tell a breakpoint from a run still going
    on another server, which leaves its next nodes in the state too.
    """
    task = context.current_task
    return task is not None and task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED


def pending_interrupts(snapshot: StateSnapshot) -> list[Interrupt]:
    """The interrupts of the graph that still wait for an answer, in LangGraph's order.

    Several nodes of one step may interrupt at once. An answer to one of them
    lets its node finish, and the others keep waiting. LangGraph 1.0 still
    lists the answered interrupt in ``StateSnapshot.interrupts`` then, so an
    interrupt waits while its task has no result; a snapshot whose tasks
    name none falls back to ``interrupts``.
    """
    waiting = [
        interrupt
        for task in snapshot.tasks
        if getattr(task, "result", None) is None
        for interrupt in task.interrupts
    ]
    return waiting or list(snapshot.interrupts)


def _answered_interrupt(context: "RequestContext", pending: list[Interrupt]) -> Optional[Interrupt]:
    """The waiting interrupt the message answers: the one it names, else the first; None when it names one that does not wait."""
    named = named_question_id(context.message)
    if named is None:
        return pending[0]
    return next((interrupt for interrupt in pending if interrupt.id == named), None)
