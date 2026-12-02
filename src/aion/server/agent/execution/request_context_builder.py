"""Request context builder, and the query that finds the task a message without a task id continues."""

import logging

from a2a.server.agent_execution import RequestContext, RequestContextBuilder
from a2a.server.context import ServerCallContext
from a2a.server.id_generator import IDGenerator
from a2a.types.a2a_pb2 import SendMessageRequest, Task

from aion.server.auth import has_individual_access
from aion.server.tasks.stores.base_task_store import BaseTaskStore
from aion.server.tasks.turns import TAKEN_TURN_STATE_KEY, TAKES_TURN_STATE_KEY, ConversationTurns
from aion.server.a2a.utils import is_task_interrupted

from .pool import context_busy

logger = logging.getLogger(__name__)


class AionRequestContextBuilder(RequestContextBuilder):
    """Builds the request context, and finds the waiting task a message continues.

    Which task a message without a task id continues is decided once, before
    the task is set up: ``AionRequestHandler`` asks ``interrupted_task`` and
    makes the message name the task it continues. ``build`` then takes the
    message's task id as it is.

    ``build`` is also where a turn of the framework executor takes its
    context (``aion.server.tasks.turns``): the task the turn belongs to is
    known there, new or continued, and a refusal still creates no task.
    """

    def __init__(
            self,
            task_store: BaseTaskStore | None = None,
            task_id_generator: IDGenerator | None = None,
            context_id_generator: IDGenerator | None = None,
            auto_discover_interrupted_task: bool = True,
            turns: ConversationTurns | None = None,
    ) -> None:
        """Initializes the builder.

        Args:
            task_store: The task store ``interrupted_task`` searches.
            task_id_generator: ID generator for new task IDs. Defaults to None.
            context_id_generator: ID generator for new context IDs. Defaults to None.
            auto_discover_interrupted_task: If True, a message with a context
                id and no task id continues the caller's task waiting for
                input in that context (``interrupted_task``).
            turns: Which turn holds each context; without it a message
                takes no context and is never refused as busy.
        """
        self._task_store = task_store
        self._turns = turns
        self._task_id_generator = task_id_generator
        self._context_id_generator = context_id_generator
        self._auto_discover_interrupted_task = auto_discover_interrupted_task

    async def build(
            self,
            context: ServerCallContext,
            params: SendMessageRequest | None = None,
            task_id: str | None = None,
            context_id: str | None = None,
            task: Task | None = None,
    ) -> RequestContext:
        """Builds the request context for an agent execution, without referred tasks.

        A message the request handler admitted as a turn of the framework
        executor takes its context for the turn first; the context and task
        it took are kept on the call context for the turn and for
        ``withdraw_turn``.

        Args:
            context: The server call context, containing metadata about the call.
            params: The parameters of the incoming message send request.
            task_id: The ID of the task being executed.
            context_id: The ID of the current execution context.
            task: The primary task object associated with the request.

        Returns:
            An instance of RequestContext populated with the provided information.

        Raises:
            InvalidParamsError: ``context_busy``: another task's turn holds
                the context.
        """
        request_context = RequestContext(
            call_context=context,
            request=params,
            task_id=task_id,
            context_id=context_id,
            task=task,
            related_tasks=[],
            task_id_generator=self._task_id_generator,
            context_id_generator=self._context_id_generator,
        )
        if self._turns is not None and context is not None and context.state.get(TAKES_TURN_STATE_KEY):
            await self._take_turn(request_context, context)
        return request_context

    async def withdraw_turn(self, context: ServerCallContext) -> None:
        """Give up the context ``build`` took for a request that failed before its turn could run.

        Only a context the request's own take wrote is released: one a turn
        of the same task held stays with that turn.
        """
        taken = context.state.pop(TAKEN_TURN_STATE_KEY, None)
        if taken is None or self._turns is None:
            return
        context_id, task_id, wrote = taken
        if wrote:
            await self._turns.end(context_id, task_id)

    async def _take_turn(self, request_context: RequestContext, context: ServerCallContext) -> None:
        """Take the request's context for its turn, or refuse it with ``context_busy``.

        The refusal names the task whose turn holds the context only when
        the caller's own store read finds it: another caller's task is not
        named.
        """
        context_id = request_context.context_id
        task_id = request_context.task_id
        taken = await self._turns.take(context_id, task_id)
        holder = taken.refused_by
        if holder is None:
            context.state[TAKEN_TURN_STATE_KEY] = (context_id, task_id, taken.wrote)
            return
        own = bool(holder) and self._task_store is not None and await self._task_store.get(holder, context) is not None
        logger.info("Refused a message into context %s: another task's turn holds it", context_id)
        raise context_busy(context_id, holder if own else None)

    async def interrupted_task(
            self,
            context_id: str,
            context: ServerCallContext,
            routed_extension: str | None = None,
    ) -> Task | None:
        """The caller-owned waiting task of one executor that a message to ``context_id`` without a task id continues.

        It is the caller's newest task in the context of the executor the
        message addresses - the executable extension ``routed_extension``
        names, or the agent's framework executor for None - when that task
        waits for input (``INPUT_REQUIRED``, ``AUTH_REQUIRED``). A waiting
        task of another executor is not continued by the message.

        None when auto-discovery is off or there is no such task. A caller
        without individual access owns none to return to: its shared
        attribution cannot tell whose interrupted task it would be.
        """
        if (
            not self._auto_discover_interrupted_task
            or not self._task_store
            or not has_individual_access(context)
        ):
            return None

        last_task = await self._task_store.get_context_last_routed_task(
            context_id=context_id,
            routed_extension=routed_extension,
            context=context,
        )
        if last_task is None:
            return None

        if not is_task_interrupted(last_task):
            return None
        return last_task
