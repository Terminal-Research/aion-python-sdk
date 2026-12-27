"""Framework-agnostic A2A executor: runs every task with the executor the pool gives it."""
import asyncio
import logging
import uuid
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Optional, Tuple

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import Event, EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import Message, Part, Task, TaskState, TaskStatus, TaskStatusUpdateEvent
from a2a.utils.errors import (
    A2AError,
    InvalidParamsError,
    TaskNotCancelableError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from aion.core.a2a import codes
from aion.core.a2a.enums import A2AMetadataKey
from aion.core.a2a.errors import error_parts
from aion.core.a2a.file_contents import CALL_CONTEXT_KEY, FileContents, keeping_file_contents
from aion.core.constants import USAGE_ATTRIBUTION_EXTENSION_URI_V1
from aion.core.exceptions import AionAuthenticationError, ExtensionRejection, InvalidPrincipalError
from aion.core.runtime import (
    AionRuntimeContextBuilder,
    ExtensionActivationError,
    aion_a2a_extension_registry,
)
from aion.core.runtime.context.extensions import AionRuntimeExtensions
from aion.core.runtime.context.registry import AionRuntimeContextRegistry
from aion.core.runtime.context.models import AionRuntimeContext
from aion.server.a2a.constants import ACTIVE_TASK_STATES, NON_ACTIVE_TASK_STATES, TERMINAL_TASK_STATES
from aion.server.a2a.response_extensions import ResponseServiceParameters
from aion.server.a2a.utils import routed_extension_of
from aion.server.agent.adapters import AgentFrameworkExecutor, ExecutionConfig, StateScope, TaskExecutor
from aion.server.agent.aion_agent import AionAgent
from aion.server.agent.execution.scope import set_task_id
from aion.server.auth.caller import verified_caller
from aion.server.auth.usage import usage_scope
from aion.server.auth.verifier import TokenVerifier
from aion.server.files.a2a import A2AFileTransformer
from aion.server.files.turn import TurnFiles, turn_files
from aion.server.opentelemetry import traced
from aion.server.tasks.conversation import StoredConversations
from aion.server.tasks.outcomes import TaskOutcomes
from aion.server.tasks.turns import TAKEN_TURN_STATE_KEY, ConversationTurns, holding_context

from .context.attribution import callback_attribution
from .event_pipeline import AionEventPipeline, OutboundFileNotStoredError
from .extensions import ExtensionExecutor
from .pool import EXTENSION_ROUTE_STATE_KEY, TaskExecutorPool, task_busy
from .whole_sections import whole_sections

logger = logging.getLogger(__name__)

# Task metadata key recording the extension a task is routed to. See
# docs/development/extension-exposure.md, "Task-routing".
_ROUTED_EXTENSION = A2AMetadataKey.ROUTED_EXTENSION.value

TURN_SPAN_NAME = "aion.server.agent.execution.request_executor.execute"
"""Name of an agent turn's span: what the agent's log lines carry in ``span.name`` while it answers."""

CANCEL_GRACE_SECONDS = 15.0
"""How long a caller's cancel waits for a running turn its executor stops to end, before the task is cancelled."""

CRASH_REASON = (
    "The agent stopped on an unexpected error. Its log has the details under task {task_id}."
)
"""What the task of a crashed turn says: that it crashed, and where to look.

The exception's own text stays in the log; it may name paths, hosts or
whatever the agent interpolated into it.
"""

SHUTDOWN_REASON = "The server stopped while the task was running; send the request again."
"""What the task of a turn a server shutdown stopped says."""

_CANCEL = "cancel"
_SHUTDOWN = "shutdown"


def _new_task(message: Message) -> Task:
    """The task a message starts: SUBMITTED, with the message as its history.

    It takes the message's task and context ids, which a2a-sdk has filled in
    by now, or new ones. The message is kept as it arrived. Whether it may
    start a task was settled before the task existed: the request handler
    refuses one that does not come from the user, or carries nothing
    (``aion.server.core.app.handlers.request_handler``). Nothing else about
    it is judged here - an empty text part, which A2A allows, is no reason to
    fail a task, and the adapters read no text from it.
    """
    return Task(
        id=message.task_id or str(uuid.uuid4()),
        context_id=message.context_id or str(uuid.uuid4()),
        status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        history=[message],
    )


def public_reason_of(error: BaseException) -> Optional[str]:
    """The first reason a caller may read, along ``error``'s chain of causes.

    Frameworks and libraries wrap what an agent raises - an executor
    re-raises it as its own error, a model client wraps the SDK's refusal -
    so the error the server catches is often not the one that carries the
    reason. Causes are followed the way Python prints them: an explicit
    ``__cause__`` first, else the implicit ``__context__`` unless it was
    suppressed.

    Args:
        error: The exception a turn ended on.

    Returns:
        The first non-empty ``public_reason`` found, or None when nothing in
        the chain carries one.
    """
    seen: set[int] = set()
    current: Optional[BaseException] = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        reason = getattr(current, "public_reason", None)
        if isinstance(reason, str) and reason:
            return reason
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return None


def attribution_runtime_context(call_context: Optional[ServerCallContext]) -> AionRuntimeContext:
    """The runtime context of a request that carries no message: its usage attribution and nothing else.

    A request without a message - a read, a cancel - routes nothing and runs
    no turn of its own, so of the extensions it declares only the usage
    attribution is activated, by the rules a message follows: its URI
    declared in ``A2A-Extensions`` and its carrier in
    ``Aion-Usage-Attribution``. Every other declaration is left out of the
    context, unverified: there is no message to carry its payload, and it
    must not fail the request.

    Args:
        call_context: The request's call context; None declares nothing.

    Returns:
        A context whose extensions hold at most the usage attribution, with
        the forwarded attribution set when the request activated it.

    Raises:
        ExtensionActivationError: The extension was declared and does not
            verify: its carrier is missing or empty, or the agent does not
            enable it.
        AionAuthenticationError: A carrier was sent without the declaration.
    """
    requested = getattr(call_context, "requested_extensions", None) or ()
    declaration = SimpleNamespace(
        message=None,
        metadata={},
        requested_extensions={uri for uri in requested if uri == USAGE_ATTRIBUTION_EXTENSION_URI_V1},
        call_context=call_context,
    )
    descriptors = [
        descriptor
        for descriptor in aion_a2a_extension_registry.get_all()
        if descriptor.uri == USAGE_ATTRIBUTION_EXTENSION_URI_V1
    ]
    collected = AionRuntimeExtensions.collect(declaration, descriptors)
    extensions = AionRuntimeExtensions(
        {uri: collected.get(uri) for uri in collected.activated_uris}
    )
    runtime_context = AionRuntimeContext(extensions=extensions)
    return runtime_context.replace(
        callback_attribution=callback_attribution(call_context, runtime_context)
    )


@dataclass
class _Turn:
    """A turn of a task running in this process.

    Attributes:
        executor: The executor running it.
        config: The execution it was started with.
        finished: Set once the turn has ended, however it ended.
        stopped_for: Why its executor was asked to stop it - ``_CANCEL`` or
            ``_SHUTDOWN`` - once it was; it is asked once.
        stoppable: Whether the executor took the request to stop it, so the
            server waits for the turn to end.
        terminal: Whether the task has its outcome: the turn's own, or the
            one the server wrote when the turn it stopped ended.
        closing: Whether the executor's events are over and the server is
            closing the task: an outcome stored from then on may be the
            server's own.
        ended_elsewhere: Whether another writer stored the task's outcome
            while the turn ran - a cancel that reached another server, or the
            abandoned-task sweep. Nothing the turn yields afterwards is
            written.
    """

    executor: TaskExecutor
    config: ExecutionConfig
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    stopped_for: Optional[str] = None
    stoppable: bool = False
    terminal: bool = False
    closing: bool = False
    ended_elsewhere: bool = False


class AionAgentRequestExecutor(AgentExecutor):
    """The A2A executor of an Aion agent: every task runs on the executor the pool gives it.

    The pool (``TaskExecutorPool``) holds the agent's framework executor and the
    executors of the executable extensions the agent enables. A new task
    goes to the extension its request activates, as the request handler
    decided before the task existed, and records it in its metadata; every
    later message and cancel of the task goes to the same executor. Every
    executor is driven the same way, and the turn around it is the server's:

    * a turn that raises fails its task. A turn that fails says why on its
      FAILED status, which the stream closes with, the unary call answers
      and a later `tasks/get` returns: a file that could not be stored and
      any error carrying a ``public_reason`` - the agent's own
      ``TaskFailedError``, or an SDK error naming what the deployment lacks
      - give their sentence, and the request ends normally. Any other error
      is a crash: it is logged with its traceback, the task names it as one
      and points at the log, and the request ends normally too. An executor
      that refuses its request (``ExtensionRejection``) closes the task
      ``REJECTED`` with the refusal. A task of an executable extension
      carries the code of its outcome in the extension's error shape
      (``aion.core.a2a.errors``);
    * a cancel asks the executor of a turn running here to stop it and waits
      up to ``CANCEL_GRACE_SECONDS`` for an executor that took the request;
      the stopped turn's task is closed ``CANCELED`` through the run's own
      queue, so a stream open on it closes with it - unless the turn closed
      the task with an outcome of its own first. Otherwise ``CANCELED`` is
      written into the cancel's queue;
    * a server shutdown asks every running turn to stop at once and waits
      for the ones whose executor took the request; a turn that ends without
      an outcome is closed ``FAILED`` coded ``server_shutdown``;
    * a turn whose task another writer ended - a cancel that reached another
      server, or the abandoned-task sweep - is stopped as a cancel here
      stops it, as soon as the task's event stream shows the outcome
      (``TaskOutcomes``, on a server that has one): its executor is asked to
      stop and given ``CANCEL_GRACE_SECONDS`` to end, and one that does not
      end by then is torn down. Nothing the turn yields after the outcome is
      written, since the task already has it;
    * a turn whose events have lost their consumer - the run's queue closed
      while the turn goes on - is asked to stop, and nothing more of it is
      written; a turn torn down before its outcome - its producer cancelled
      when a2a-sdk found another writer's version at the turn's write - is
      asked to stop as well;
    * a turn of the framework executor holds its context while it runs
      (``aion.server.tasks.turns``, with ``turns``): its message took the
      context when it was admitted, the turn takes it again as it starts and
      releases it as it ends. A turn that finds another task's turn holding
      the context as it starts is not run. While it runs, every write of the
      context's framework state checks that the turn still holds it.

    An agent whose ``capabilities.streaming`` is false gets each section of
    ``aion:stream-delta`` its executor streams as one chunk, once the section
    has ended (``whole_sections``).

    If an A2AFileTransformer is provided, inline (base64) file parts in
    everything the agent sends out - status and artifact updates, and the
    Message or Task an agent returns through its outbox - are stored and
    replaced with URL parts before being delivered. A file that could not be
    stored fails the task: the rest of its event still reaches the client and
    the run stops. The framework executor that produced the event is asked to
    forget it (``discard_undelivered``), so a copy the framework kept cannot
    be read back by a later turn. Inline bytes never reach the task record.
    """

    def __init__(
            self,
            aion_agent: AionAgent,
            file_transformer: Optional[A2AFileTransformer] = None,
            extensions: Optional[Mapping[str, ExtensionExecutor]] = None,
            conversations: Optional[StoredConversations] = None,
            outcomes: Optional[TaskOutcomes] = None,
            turns: Optional[ConversationTurns] = None,
            verifier: Optional[TokenVerifier] = None,
            version_id: Optional[str] = None,
    ):
        """Build the executor over the agent's framework executor and the extensions' executors.

        Args:
            aion_agent: The built agent: its framework executor, its id and
                its owner resolver, which key the framework state of a turn.
            file_transformer: Stores the inline files the agent sends out.
            extensions: The executor of each executable extension the agent
                enables, by URI.
            conversations: Builds the history of each turn's conversation,
                installed on the turn's runtime context; without it a turn
                reads no history (``aion.core.agent.conversation``).
            outcomes: Tells a running turn that another writer stored its
                task's outcome; without it a turn learns that only when its
                own write meets the new version.
            turns: Which turn holds each context - the one the request
                context builder takes contexts on; without it no turn holds
                its context.
            verifier: Shared invocation keys for lazy usage verification.
            version_id: Version established by the managed runtime, if known.
        """
        self._verifier = verifier
        self._version_id = version_id
        self.agent = aion_agent
        self.pool = TaskExecutorPool(default=aion_agent.get_executor(), extensions=dict(extensions or {}))
        self._file_transformer = file_transformer
        self._conversations = conversations
        self._outcomes = outcomes
        self._conversation_turns = turns
        # The turn each task is running in this process.
        self._turns: dict[str, _Turn] = {}
        # What follows the outcome of each running turn's task, kept until it ends.
        self._followers: set[asyncio.Task] = set()

    def route(self, extensions: "AionRuntimeExtensions") -> Optional[str]:
        """The executable extension a new task with these extensions goes to, or None for the framework executor."""
        return self.pool.route(extensions)

    def admit_continuation(self, task: Task) -> None:
        """Admit a message that continues ``task``, before the task is changed.

        A task is served by the executor it was routed to and by nothing
        else: on a server without that executor - an extension another image
        has - the message is refused with ``extension_unavailable``. While
        the task's turn runs, its executor decides
        (``TaskExecutor.message_to_busy_task``): the message is admitted as
        the task's next turn, or refused with ``task_busy``. A task
        waiting for input is admitted.

        Raises:
            InvalidParamsError: ``extension_unavailable`` or ``task_busy``;
                the task is left as it is.
        """
        uri = routed_extension_of(task)
        try:
            executor = self.pool.get(uri)
        except InvalidParamsError:
            logger.info("Refused a message into task %s: extension %s is not served here", task.id, uri)
            raise
        if task.status.state in ACTIVE_TASK_STATES and executor.message_to_busy_task == "refuse":
            logger.info("Refused a message into the running task %s", task.id)
            raise task_busy(task.context_id, task.id)

    async def stop_turns(self, within: float) -> None:
        """Stop the turns running here, at the start of a server shutdown.

        a2a-sdk's drain cancels an execution without asking it to stop, so
        every running turn's executor is asked first, all at once, and the
        turns whose executor took the request are awaited together, for at
        most ``within`` seconds. A turn that ends without an outcome is
        closed ``FAILED`` coded ``server_shutdown``; one still running then is
        left to the drain.

        Args:
            within: The window the shutdown budget gives the turns, in seconds.
        """
        turns = list(self._turns.values())
        if not turns:
            return
        logger.info("Stopping %d running turn(s) for the server shutdown", len(turns))
        stopped = await asyncio.gather(*(self._stop(turn, within, _SHUTDOWN) for turn in turns))
        waiters = [asyncio.ensure_future(turn.finished.wait()) for turn, took in zip(turns, stopped) if took]
        if not waiters:
            return
        _done, pending = await asyncio.wait(waiters, timeout=within)
        for waiter in pending:
            waiter.cancel()
        if pending:
            logger.warning("%d turn(s) did not end within %.1fs of the shutdown", len(pending), within)

    async def close_executors(self, within: float) -> None:
        """Close the pool's executors, at the end of a server shutdown, for at most ``within`` seconds.

        Called once the running turns were stopped and their tasks settled,
        with the cleanup window of the shutdown budget
        (``aion.server.shutdown.ShutdownBudget.cleanup``); an executor still
        closing then is left to the process exit.
        """
        try:
            await asyncio.wait_for(self.pool.aclose(), timeout=within)
        except asyncio.TimeoutError:
            logger.warning("The executors did not close within %.1fs of the shutdown", within)

    async def _stop(self, turn: _Turn, within: Optional[float], reason: str = _CANCEL) -> bool:
        """Ask the turn's executor to stop it, once; whether the executor took the request.

        An executor that cannot stop a turn raises ``UnsupportedOperationError``;
        one that fails is logged. Neither is waited for.
        """
        if turn.stopped_for is not None:
            return turn.stoppable
        turn.stopped_for = reason
        try:
            await turn.executor.cancel(turn.config, within=within)
        except UnsupportedOperationError:
            logger.debug("The executor of task %s cannot stop its turn", turn.config.task_id)
            return False
        except Exception:
            logger.exception("Asking the executor of task %s to stop its turn failed", turn.config.task_id)
            return False
        turn.stoppable = True
        return True

    async def execute(
            self,
            context: RequestContext,
            event_queue: EventQueue,
    ) -> None:
        """Consume the entire execution stream within its request-local scope, inside the turn's span.

        The span, ``TURN_SPAN_NAME``, is what the agent's log lines name
        while it answers, and it sits inside the span of the A2A method that
        started the turn.
        """
        caller = verified_caller(getattr(context, "call_context", None))
        ion = caller.gateway.terminal_agent_environment_id if caller and caller.gateway else None
        with traced(
                TURN_SPAN_NAME,
                attributes={"a2a.task.id": context.task_id, "gen_ai.conversation.id": context.context_id},
        ), usage_scope(self._verifier, self._version_id, ion=ion):
            previous = await AionRuntimeContextRegistry.aget_current_context()
            try:
                await self._execute(context, event_queue)
            finally:
                await AionRuntimeContextRegistry.aset_current_context(previous)

    async def _execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Run one turn, holding its context when its message took it; execute() owns restoration on every exit path.

        A turn that cannot take its context back as it starts - another
        task's turn took it - is not run, as a turn of a task that already
        has an outcome is not: raising would fail the task.
        """
        taken = self._taken_turn(context)
        if taken is None:
            await self._run_request(context, event_queue)
            return
        turns, context_id, task_id = taken
        if not await turns.begin(context_id, task_id):
            logger.warning(
                "The turn of task %s is not run: another task's turn holds context %s", task_id, context_id
            )
            return
        try:
            with holding_context(turns, context_id, task_id):
                await self._run_request(context, event_queue)
        finally:
            try:
                await turns.end(context_id, task_id)
            except Exception:  # noqa: BLE001 - a context left with a turn that does not run frees itself (aion.server.tasks.turns)
                logger.warning("Could not release context %s after the turn of task %s", context_id, task_id, exc_info=True)

    def _taken_turn(self, context: RequestContext) -> Optional[Tuple[ConversationTurns, str, str]]:
        """The context and task whose context the request's message took, consumed once; None when it took none."""
        state = getattr(getattr(context, "call_context", None), "state", None)
        if self._conversation_turns is None or not isinstance(state, MutableMapping):
            return None
        taken = state.pop(TAKEN_TURN_STATE_KEY, None)
        if taken is None:
            return None
        context_id, task_id, _wrote = taken
        return self._conversation_turns, context_id, task_id

    async def _run_request(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Run the request's turn: create or resume its task and hand the turn's events on.

        Everything between the task and its turn - the runtime context, the
        route, the announcement of the task, the turn's files and pipeline -
        is prepared under the same rule as the turn itself: a refusal
        (an ``A2AError``) is raised to the caller, and anything else is a
        crash, logged with its traceback and closing the task as FAILED with
        ``CRASH_REASON`` (``_fail_before_turn``). Raised, it would have
        a2a-sdk write a FAILED of its own, without a reason.
        """
        error = self._validate_request(context)
        if error:
            raise InvalidParamsError()

        execution = await self._get_task_for_execution(context)
        if execution is None:
            return

        task, is_new_task = execution
        # Local, not instance state: one executor instance serves every
        # concurrent request, so an attribute here would be overwritten by
        # whichever execution started most recently.
        task_updater = TaskUpdater(event_queue, task.id, task.context_id)
        announced = False

        try:
            try:
                response_parameters = await self._setup_runtime_context(context, task)
            except (ExtensionActivationError, AionAuthenticationError, InvalidPrincipalError) as ex:
                raise InvalidParamsError(message=str(ex)) from ex

            # A new task takes the route the request handler admitted before the
            # task existed and records it - only the server decides which executor
            # a task belongs to; a continued task recalls it.
            uri = self._admitted_route(context) if is_new_task else routed_extension_of(task)
            executor = self.pool.get(uri)
            if is_new_task and uri is not None:
                task.metadata[_ROUTED_EXTENSION] = uri
            config = self._config(context, task)

            if is_new_task:
                logger.info("Created task")
                await event_queue.enqueue_event(task)
            else:
                logger.info("Resuming task")
                # A resumed task announces nothing of its own, so the turn is
                # acknowledged here instead of on the agent's first event: the
                # client learns the task is working without waiting out the model.
                await task_updater.start_work()
            announced = True

            # The turn's files are stored once, whether the pipeline or the
            # framework's state asks first (``aion.server.files.turn``).
            files = (
                TurnFiles(self._file_transformer, context_id=task.context_id, task_id=task.id)
                if self._file_transformer is not None and self._file_transformer.is_active
                else None
            )
            pipeline = AionEventPipeline(
                event_queue,
                task_updater,
                self._file_transformer,
                task_started=not is_new_task,
                response_parameters=response_parameters,
                prior_message_ids=frozenset(
                    [message.message_id for message in task.history]
                    + ([task.status.message.message_id] if task.status.HasField('message') else [])
                ),
                queued_before=0 if is_new_task else 1,
                turn_uploads=files.uploads if files is not None else None,
            )
        except A2AError:
            raise
        except Exception as ex:
            logger.exception("Task crashed before its turn started: %s", ex)
            await self._fail_before_turn(task, task_updater, event_queue, announce=is_new_task and not announced)
            return

        turn = _Turn(executor, config)
        self._turns[task.id] = turn
        follower = self._follow_outcome(turn, task.id, pipeline)
        try:
            # What the turn reads and stores is kept for the turn, starting
            # with the files its request stored (``aion.core.a2a.file_contents``).
            with turn_files(files), keeping_file_contents(_request_file_contents(context)):
                await self._run_turn(turn, task, context, event_queue, task_updater, pipeline, is_new_task)
        finally:
            turn.finished.set()
            if self._turns.get(task.id) is turn:
                del self._turns[task.id]
            # A follower that is stopping the turn ends by itself, once the
            # executor took the request; it is not interrupted in it.
            if follower is not None and not turn.ended_elsewhere:
                follower.cancel()

    def _follow_outcome(self, turn: _Turn, task_id: str, pipeline: AionEventPipeline) -> Optional[asyncio.Task]:
        """Start following the outcome of the turn's task, on a server with ``TaskOutcomes``."""
        if self._outcomes is None:
            return None
        follower = asyncio.create_task(
            self._stop_when_ended_elsewhere(self._outcomes, turn, task_id, pipeline, asyncio.current_task()),
            name=f"outcome:{task_id}",
        )
        self._followers.add(follower)
        follower.add_done_callback(self._followers.discard)
        return follower

    async def _stop_when_ended_elsewhere(
            self,
            outcomes: TaskOutcomes,
            turn: _Turn,
            task_id: str,
            pipeline: AionEventPipeline,
            execution: Optional[asyncio.Task],
    ) -> None:
        """Stop the turn as a cancel here stops it once another writer stored its task's outcome.

        The outcome is another writer's when the turn has not reported one
        itself, the server has not asked its executor to stop, and the
        executor's events are not over yet: from then on the server writes
        the task's outcome itself. The executor is asked to stop and given
        ``CANCEL_GRACE_SECONDS``; the turn is torn down - its execution
        cancelled, as a2a-sdk cancels a producer - when the executor cannot
        stop it or it does not end in time. A failure to follow the task is
        logged and leaves the turn to a2a-sdk, which stops it at its next
        write.
        """
        try:
            state = await outcomes.wait(task_id)
        except Exception:  # noqa: BLE001 - the turn runs on; a2a-sdk still stops it at its next write
            logger.warning("Could not follow the outcome of task %s", task_id, exc_info=True)
            return
        if state is None or turn.closing or turn.stopped_for is not None or pipeline.terminal_seen:
            return
        turn.ended_elsewhere = True
        logger.info(
            "Task %s was ended as %s by another writer; its turn is stopped", task_id, TaskState.Name(state)
        )
        if await self._stop(turn, CANCEL_GRACE_SECONDS, _CANCEL):
            try:
                await asyncio.wait_for(turn.finished.wait(), CANCEL_GRACE_SECONDS)
                return
            except TimeoutError:
                logger.warning(
                    "The turn of task %s did not end within %.0fs of its task's end; it is torn down",
                    task_id,
                    CANCEL_GRACE_SECONDS,
                )
        if execution is not None and not turn.finished.is_set():
            execution.cancel()

    async def _run_turn(
            self,
            turn: _Turn,
            task: Task,
            context: RequestContext,
            event_queue: EventQueue,
            task_updater: TaskUpdater,
            pipeline: AionEventPipeline,
            is_new_task: bool,
    ) -> None:
        """Hand the turn's events on, and close its task when the turn breaks, is refused or is stopped."""
        executor, config = turn.executor, turn.config
        events: Any = None
        outcome: Optional[int] = None
        try:
            try:
                events = executor.stream(context, config) if is_new_task else executor.resume(context, config)
                if not self.agent.config.capabilities.streaming:
                    events = whole_sections(events)
                async for agent_event in events:
                    if turn.ended_elsewhere:
                        # The task already has its outcome: what the stopping
                        # turn still yields is not written.
                        continue
                    if event_queue.is_closed() is True:
                        logger.warning(
                            "The events of task %s have no consumer any more; its executor is asked to stop "
                            "and the turn writes nothing more",
                            task.id,
                        )
                        await self._stop(turn, None)
                        return
                    if isinstance(agent_event, TaskStatusUpdateEvent):
                        outcome = agent_event.status.state
                    await pipeline.process(agent_event)
            finally:
                turn.closing = True

        except OutboundFileNotStoredError as ex:
            # Each file's reason is already logged, one WARNING line per file.
            await self._discard_undelivered(turn, ex.event)
            await self._close_task(task_updater, pipeline, task, reason=ex.public_reason)
        except ExtensionRejection as rejection:
            logger.info("Task %s was refused [%s]: %s", task.id, rejection.code, rejection.message)
            await self._close_task(
                task_updater,
                pipeline,
                task,
                reason=rejection.message,
                code=rejection.code,
                retryable=rejection.retryable,
                state=TaskState.TASK_STATE_REJECTED,
            )
        except asyncio.CancelledError:
            if outcome not in NON_ACTIVE_TASK_STATES:
                # Torn down before its outcome: another writer ended the task,
                # or the server is draining. The executor stops too.
                logger.info("The turn of task %s ended before its outcome; its executor is asked to stop", task.id)
                await self._stop(turn, None)
            raise
        except Exception as ex:
            reason = public_reason_of(ex)
            if reason is not None:
                # An outcome its raiser put in words for the caller - the
                # agent itself, or the SDK naming what a deployment lacks -
                # not a crash: the task fails saying so, and the request ends
                # normally. Raising would have a2a-sdk log it as an unexpected
                # error, twice and with a traceback.
                logger.warning("Task failed: %s", ex)
                await self._close_task(task_updater, pipeline, task, reason=reason)
                return
            # A crash: logged here with its traceback, and the task fails
            # saying it crashed. The request ends normally, so the FAILED with
            # that sentence is the task's only outcome: a raised error would
            # have a2a-sdk write a bare FAILED of its own, directly to the
            # store and ahead of the queued one.
            logger.exception("Task crashed: %s", ex)
            await self._close_task(task_updater, pipeline, task, reason=CRASH_REASON.format(task_id=task.id))
        else:
            if turn.stoppable and outcome not in NON_ACTIVE_TASK_STATES:
                await self._close_stopped(turn, task, task_updater, pipeline)
        finally:
            turn.terminal = turn.terminal or pipeline.terminal_seen
            await _close(events)

    async def _close_stopped(
            self, turn: _Turn, task: Task, task_updater: TaskUpdater, pipeline: AionEventPipeline
    ) -> None:
        """Close the task of a turn the server stopped, through the run's own queue: ``CANCELED`` or ``server_shutdown``.

        The task of a turn stopped because another writer ended it already
        has its outcome: the ``CANCELED`` written for it meets that writer's
        version and is refused, and a2a-sdk rereads the task, closes the
        run's streams with the stored outcome and ends the run.
        """
        if turn.stopped_for == _SHUTDOWN:
            await self._close_task(task_updater, pipeline, task, reason=SHUTDOWN_REASON, code=codes.SERVER_SHUTDOWN)
        elif not pipeline.terminal_seen:
            try:
                await task_updater.cancel()
            except Exception:  # noqa: BLE001 - the cancel writes CANCELED itself then
                logger.exception("Could not close the stopped turn of task %s as cancelled", task.id)
                return
        turn.terminal = True

    async def _discard_undelivered(self, turn: _Turn, event: Event) -> None:
        """Let the framework executor that produced an event that never reached the task forget it.

        Runs before the task is closed, so a turn that follows the FAILED
        state cannot read back what the client never received. An extension's
        executor keeps no copy of its own. Failures are logged and swallowed:
        the task fails either way.
        """
        if not isinstance(turn.executor, AgentFrameworkExecutor):
            return
        try:
            await turn.executor.discard_undelivered(turn.config, event)
        except Exception:  # noqa: BLE001 - must not mask the original failure
            logger.exception("Could not discard an event that was not delivered")

    @staticmethod
    async def _close_task(
            task_updater: TaskUpdater,
            pipeline: AionEventPipeline,
            task: Task,
            reason: Optional[str] = None,
            *,
            code: str = codes.INTERNAL_ERROR,
            retryable: Optional[bool] = None,
            state: int = TaskState.TASK_STATE_FAILED,
    ) -> None:
        """Put the task of a turn that broke, was refused or was stopped into its final state.

        The JSON-RPC error alone only reaches the caller of this one request:
        the task itself would stay WORKING in the store forever, so a later
        `tasks/get` — or any client that reconnects — sees work that is
        permanently in progress. Skipped when the producer already emitted a
        terminal state, since that outcome is the authoritative one.

        ``reason`` becomes the status's message, so the stream, the unary
        answer and a later `tasks/get` all say why. It is always a sentence
        written for the caller - a public reason, a refusal, or the crash
        notice - never an exception's own text. A task of an executable
        extension carries it in the extension's error shape, with ``code``
        and whether repeating can succeed. Failures here are swallowed so
        they cannot mask the original error.

        Args:
            task_updater: Updater bound to the turn's task.
            pipeline: Pipeline that processed the turn's events, consulted
                for whether a terminal state was already reported.
            task: The turn's task.
            reason: Sentence the caller reads, or None for a bare status.
            code: The outcome's code, for a task of an executable extension.
            retryable: Whether repeating can succeed; by default the fixed
                answer for ``code``.
            state: ``FAILED`` or ``REJECTED``.
        """
        if pipeline.terminal_seen:
            return
        await AionAgentRequestExecutor._write_outcome(
            task_updater, task, reason, code=code, retryable=retryable, state=state
        )

    @staticmethod
    async def _fail_before_turn(
            task: Task, task_updater: TaskUpdater, event_queue: EventQueue, *, announce: bool
    ) -> None:
        """Close a task whose turn crashed before it started as FAILED with ``CRASH_REASON``.

        A new task the client has not been told about yet is announced first,
        as every new task is, so its stream reads SUBMITTED, then FAILED.
        Failures here are logged and swallowed: the crash is already logged.
        """
        if announce:
            try:
                await event_queue.enqueue_event(task)
            except Exception:  # noqa: BLE001 - must not mask the original failure
                logger.exception("Could not announce task %s, whose turn crashed before it started", task.id)
                return
        await AionAgentRequestExecutor._write_outcome(
            task_updater, task, CRASH_REASON.format(task_id=task.id)
        )

    @staticmethod
    async def _write_outcome(
            task_updater: TaskUpdater,
            task: Task,
            reason: Optional[str],
            *,
            code: str = codes.INTERNAL_ERROR,
            retryable: Optional[bool] = None,
            state: int = TaskState.TASK_STATE_FAILED,
    ) -> None:
        """Write the task's final state, saying ``reason``, as ``_close_task`` describes."""
        uri = routed_extension_of(task)
        if uri is not None and reason:
            if retryable is None:
                retryable = codes.RETRYABLE.get(code, False)
            parts = error_parts(uri, code, reason, retryable)
        else:
            parts = [Part(text=reason)] if reason else []
        message = task_updater.new_agent_message(parts) if parts else None
        try:
            if state == TaskState.TASK_STATE_REJECTED:
                await task_updater.reject(message=message)
            else:
                await task_updater.failed(message=message)
        except Exception:  # noqa: BLE001 - must not mask the original failure
            logger.exception("Could not close the task after its turn ended without an outcome")

    async def cancel(
            self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        """Cancel with the usage attribution of the request the cancel runs for, restoring any parent scope.

        The cancel's work - the executor's cancel, the files it reads or
        stores - runs on behalf of the usage attribution its request
        activated (``attribution_runtime_context``): the extension's URI
        declared in ``A2A-Extensions`` and its carrier in
        ``Aion-Usage-Attribution``. No other extension the request declares
        is activated: a cancel carries no message for their payloads.
        Without an activated attribution the cancel runs as the deployment's
        daemon; a declaration that does not verify, or a carrier sent
        without its declaration, never fails the cancel, which a2a-sdk
        would record as a ``FAILED`` task.
        """
        previous = await AionRuntimeContextRegistry.aget_current_context()
        try:
            await AionRuntimeContextRegistry.aset_current_context(self._cancel_runtime_context(context))
            await self._cancel(context, event_queue)
        finally:
            await AionRuntimeContextRegistry.aset_current_context(previous)

    @staticmethod
    def _cancel_runtime_context(context: RequestContext) -> AionRuntimeContext:
        """The runtime context a cancel runs in: its request's usage attribution, or none."""
        try:
            return attribution_runtime_context(context.call_context)
        except (ExtensionActivationError, AionAuthenticationError) as error:
            logger.debug("A cancel runs without usage attribution: %s", error)
        except Exception:
            logger.warning(
                "Could not read the usage attribution of a cancel; it runs as the deployment's daemon",
                exc_info=True,
            )
        return AionRuntimeContext()

    async def _cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Request cancellation of an ongoing task.

        The task's executor is asked to stop its turn. A turn running here
        whose executor took the request is given ``CANCEL_GRACE_SECONDS`` to
        end - what it yields meanwhile reaches the task through the run's
        queue, and so does the ``CANCELED`` the run closes it with, or the
        outcome the turn wrote itself; nothing more is written then.
        Otherwise ``CANCELED`` is written into this request's queue, where a
        stream open on the task receives it. A task of an extension this
        server does not serve is cancelled all the same.

        Args:
            context: A2A request context with task to cancel
            event_queue: Queue for publishing cancellation events

        Raises:
            TaskNotFoundError: if context carries no task
            TaskNotCancelableError: if the task is already in a terminal state
        """
        task = context.current_task
        if task is None:
            raise TaskNotFoundError()

        if task.status.state in TERMINAL_TASK_STATES:
            raise TaskNotCancelableError(
                message=f"Task {task.id} cannot be canceled - current state: {task.status.state}"
            )

        task_updater = TaskUpdater(event_queue, task.id, task.context_id)
        turn = self._turns.get(task.id)
        if turn is not None:
            if await self._stop(turn, CANCEL_GRACE_SECONDS, _CANCEL):
                try:
                    await asyncio.wait_for(turn.finished.wait(), CANCEL_GRACE_SECONDS)
                except TimeoutError:
                    logger.warning(
                        "The turn of task %s did not end within %.0fs of the cancel; the task is cancelled without it",
                        task.id,
                        CANCEL_GRACE_SECONDS,
                    )
            if turn.terminal:
                return
        else:
            await self._cancel_elsewhere(context, task)
        await task_updater.cancel()

    async def _cancel_elsewhere(self, context: RequestContext, task: Task) -> None:
        """Tell the task's executor about the cancel of a task with no turn here; it waits for nothing."""
        try:
            executor = self.pool.get(routed_extension_of(task))
        except InvalidParamsError:
            return
        try:
            await executor.cancel(self._config(context, task))
        except UnsupportedOperationError:
            logger.debug("The executor of task %s cannot stop a turn", task.id)
        except Exception:
            logger.exception("Telling the executor of task %s about its cancel failed", task.id)

    async def _setup_runtime_context(self, context: RequestContext, task: Task) -> ResponseServiceParameters:
        """Set the turn's runtime context, with the history of its conversation, and return its verified activation."""
        runtime_context = AionRuntimeContextBuilder.from_request_context(context)
        if runtime_context is None:
            runtime_context = AionRuntimeContext()
        runtime_context = runtime_context.replace(
            callback_attribution=callback_attribution(context.call_context, runtime_context),
            conversation=(
                self._conversations.for_turn(context.call_context, task) if self._conversations is not None else None
            ),
        )
        await AionRuntimeContextRegistry.aset_current_context(runtime_context)
        return ResponseServiceParameters(runtime_context.extensions.activated_uris)

    def _config(self, context: RequestContext, task: Task) -> ExecutionConfig:
        """The execution of the task's turn: the task, its context, and whose framework state it uses."""
        return ExecutionConfig(
            task_id=task.id,
            context_id=task.context_id,
            state_scope=StateScope.for_call(self.agent.id, context.call_context, self.agent.owner_resolver),
        )

    def _admitted_route(self, context: Optional[RequestContext]) -> Optional[str]:
        """The extension the request handler admitted a new task to, if it is one this server serves."""
        state = getattr(getattr(context, "call_context", None), "state", None)
        uri = state.get(EXTENSION_ROUTE_STATE_KEY) if isinstance(state, Mapping) else None
        return uri if isinstance(uri, str) and uri in self.pool.extensions else None

    @staticmethod
    async def _get_task_for_execution(context: RequestContext) -> Optional[Tuple[Task, bool]]:
        """Decide what this request should execute, if anything.

        An existing task is continued whenever it is not terminal. That covers
        both an interrupted task, which resumes where it stopped, and one that
        is still active, which the SDK reaches by dequeuing a second request
        for the same task: ``ActiveTask`` serialises requests through
        ``_request_queue`` and treats a follow-up message as the next turn, not
        as an error. Whether continuing means resuming a suspended run or
        simply taking another turn is the task's executor's decision, not this
        request executor's.

        A terminal task is not executed. Reaching one here is a narrow race
        rather than the normal path — the SDK already rejects a terminal task
        in ``ActiveTask.start`` and in ``subscribe``, and shuts the request
        queue down once a terminal state is consumed. The race is that the
        producer takes a request off the queue before that shutdown lands. The
        request is dropped silently instead of raising, because an exception
        out of ``execute`` is not a per-request rejection: the SDK producer
        reads it as agent failure, persists FAILED for the whole task and
        propagates the error to every subscriber.

        A new task is built from the user message alone (``_new_task``),
        which the request handler admitted before the task existed. The
        request's ``params.metadata`` is not copied into it: it
        carries what the caller sent for this turn - the daemon payload with
        its configuration variables among it - and a task's metadata is
        stored, journaled and returned to every reader of the task. The agent
        reads request metadata where it belongs: ``RequestContext.metadata``,
        the extension payloads the runtime context collects, and
        ``runtime.context.inbox``. ``task.metadata`` holds only what the
        server and its executors write, so a client cannot set a
        server-owned key such as ``aion:settledReason`` either.

        A new task's SUBMITTED status is stamped here, when the task is made.
        Every status of the turn is stamped when it is made - ``TaskUpdater``
        does it as it creates the event - while the event consumer stores this
        task later, concurrently with the turn; a time left for the consumer
        to fill in could fall after the turn's first WORKING.

        Args:
            context: Request context with optional current task

        Returns:
            Tuple of (task, is_new_task), or None when there is nothing to run.
        """
        current_task = context.current_task

        if current_task is not None:
            if current_task.status.state in TERMINAL_TASK_STATES:
                logger.warning(
                    "Skipping request for task %s already in terminal state %s",
                    current_task.id,
                    current_task.status.state,
                )
                return None

            context.current_task = current_task
            return current_task, False

        task = _new_task(context.message)
        task.status.timestamp.GetCurrentTime()
        context.current_task = task

        set_task_id(task.id)
        return task, True

    @staticmethod
    def _validate_request(context: RequestContext) -> bool:
        """Validate the request context.

        Args:
            context: Request context to validate

        Returns:
            True if validation fails, False if valid
        """
        # Add validation logic as needed
        return False


async def _close(events: Any) -> None:
    """Close the executor's stream, so a turn that ends early stops the executor's work."""
    aclose = getattr(events, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception:
        logger.exception("Closing an executor's stream failed")


def _request_file_contents(context: RequestContext) -> FileContents:
    """The file contents the turn of this request starts with: the request's own files, or none.

    They are taken off the call context, which may outlive the turn: the bytes
    go when the turn ends.
    """
    state = getattr(getattr(context, "call_context", None), "state", None)
    kept = state.pop(CALL_CONTEXT_KEY, None) if isinstance(state, dict) else None
    return kept if isinstance(kept, FileContents) else FileContents()
