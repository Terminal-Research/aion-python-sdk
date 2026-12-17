"""One turn at a time in a context: the turn that answers holds the context.

A context's framework state - its LangGraph thread, its ADK session - keeps
the conversation that every turn reads as it starts and adds to as it goes.
Two turns writing it at once lose one of them: LangGraph keeps the thread as
the last writer left it, and ADK interleaves the two exchanges. So a turn of
the agent's framework executor takes its context before it runs, and a
message that would start another turn while one holds the context is refused
with ``context_busy`` and creates no task. A message into the task whose turn
holds the context is no other turn: a2a-sdk queues it as that task's next
turn. Tasks of executable extensions do not write the framework state and
take nothing.

The turn is recorded in the context's reservation (``ContextAdmission.turn``
and ``swap_turn``) - in this process, or in ``context_reservations`` where
every server of the agent sees it. A context is free when no turn holds it,
when the task whose turn holds it has ended (completed, failed, cancelled,
rejected), or when its turn took the context ``LEFT_TURN_SECONDS`` ago or
more and that task was never stored or waits for input: no turn of it runs.
Taking a free context is one conditional write, so of two messages, on any
servers, one takes it. A write that misses because the turn changed after it
was read - the turn ended and released the context, or another message took
it - reads the turn again, so a context that is free by then is taken.

A turn's message takes the context when it is admitted
(``AionRequestContextBuilder.build``); the turn takes it again as it starts
(``begin``) and releases it as it ends (``end``). A message queued behind a
running turn of its task is admitted with the context as that turn holds it,
and its turn takes the context again when it starts; should another task's
message take the context in between, the queued turn is not run. A task
waiting for input holds nothing: the reply takes the context as any next
turn does.

A context can stay with a turn that no longer runs only when the server
fails between two writes: it stops between taking the context and storing
the task, or the turn that ended waiting for input does not release the
context - the server stops first, or the release fails. A task waiting for
input holds the context as its reply is admitted, before the task is
working again, so such a turn is let go only once it is
``LEFT_TURN_SECONDS`` old; the reply of that task to a context it was left
holding that long takes the context again, with a new time, so no other
message takes it before the reply's turn starts.

A turn whose task was ended elsewhere - cancelled on another server - can run
for a moment after another turn took the context. Every write of the
framework state checks first that the writing turn still holds its context
(``check_turn_holds_context``); a turn that does not is stopped by
``ContextTakenError`` before it writes.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Optional

from aion.server.a2a.constants import INTERRUPT_TASK_STATES, TERMINAL_TASK_STATES

from .admission import ContextAdmission, TurnMark

__all__ = [
    "TAKEN_TURN_STATE_KEY",
    "TAKES_TURN_STATE_KEY",
    "LEFT_TURN_SECONDS",
    "ContextTakenError",
    "ConversationTurns",
    "TurnTake",
    "check_turn_holds_context",
    "holding_context",
]

logger = logging.getLogger(__name__)

_TAKE_ATTEMPTS = 3
"""How many times a take reads the turn and tries the conditional write before it refuses."""

LEFT_TURN_SECONDS = 60.0
"""How long a context stays with a turn whose task was never stored or waits for input."""

TAKES_TURN_STATE_KEY = "aion:takesTurn"
"""Call context state: the request handler admitted the message as a turn of the framework executor."""

TAKEN_TURN_STATE_KEY = "aion:takenTurn"
"""Call context state: the ``(context_id, task_id, wrote)`` of the context the message took for its turn."""


class ContextTakenError(Exception):
    """A turn wrote its context's framework state after another turn took the context.

    Raised before the write, which is not made; the turn stops on it.
    """

    public_reason = "Another turn took this conversation, so this turn stopped without saving more of it."

    def __init__(self, context_id: str, task_id: str) -> None:
        super().__init__(f"The turn of task {task_id} no longer holds context {context_id}")
        self.context_id = context_id
        self.task_id = task_id


@dataclass(frozen=True)
class TurnTake:
    """What taking a context for a turn found.

    Attributes:
        refused_by: None when the context is the task's; otherwise the task
            whose turn holds it, or ``""`` when the turn changed every time
            it was read and no turn holds the context now.
        wrote: Whether the context was free and this take made it the
            task's; False when a turn of the same task already held it.
    """

    refused_by: Optional[str] = None
    wrote: bool = False


class ConversationTurns:
    """Which turn holds each context, over the reservations ``ContextAdmission`` keeps.

    The rule a context is free by, and the order of taking and releasing,
    are the same for every store; the store keeps the turn and swaps it
    conditionally. A context nothing was admitted into is not held by
    anyone and is never refused.
    """

    def __init__(self, admission: ContextAdmission) -> None:
        self._admission = admission

    async def take(self, context_id: str, task_id: str) -> TurnTake:
        """Take the context for a turn of ``task_id`` as its message is admitted.

        A context a turn of the same task holds is the task's already: the
        message is queued behind that turn, and nothing is written - unless
        the task waits for input and was left holding the context: its reply
        takes the context again, so that the context is not free to another
        message before the reply's turn starts.
        """
        for _ in range(_TAKE_ATTEMPTS):
            mark = await self._admission.turn(context_id)
            if mark is None:
                return TurnTake()
            if mark.task_id == task_id:
                if not _left(mark) or mark.task_state not in INTERRUPT_TASK_STATES:
                    return TurnTake()
                if await self._admission.swap_turn(context_id, task_id, task_id):
                    return TurnTake(wrote=True)
                continue
            if not _free(mark):
                return TurnTake(refused_by=mark.task_id)
            if await self._admission.swap_turn(context_id, mark.task_id, task_id):
                return TurnTake(wrote=True)
            # The turn changed between the read and the write: read it again.
        return TurnTake(refused_by="")

    async def begin(self, context_id: str, task_id: str) -> bool:
        """Take the context again as the turn starts; whether the turn may run.

        It is the task's already, unless the turn was queued behind another
        turn of its task, which released it as it ended.
        """
        return (await self.take(context_id, task_id)).refused_by is None

    async def end(self, context_id: str, task_id: str) -> None:
        """Release the context as the turn ends, if the task's turn still holds it.

        Also gives up a context taken for a turn whose request failed before
        it could run.
        """
        await self._admission.swap_turn(context_id, task_id, None)

    async def holds(self, context_id: str, task_id: str) -> bool:
        """Whether the turn of ``task_id`` still holds the context."""
        mark = await self._admission.turn(context_id)
        return mark is None or mark.task_id == task_id


def _free(mark: TurnMark) -> bool:
    """Whether another turn may take a context held as ``mark`` says."""
    if mark.task_id is None:
        return True
    if mark.task_state in TERMINAL_TASK_STATES:
        return True
    if mark.task_state is None or mark.task_state in INTERRUPT_TASK_STATES:
        return _left(mark)
    return False


def _left(mark: TurnMark) -> bool:
    """Whether the turn in ``mark`` took its context ``LEFT_TURN_SECONDS`` ago or more."""
    return mark.age is not None and mark.age >= LEFT_TURN_SECONDS


_HOLDING: ContextVar[Optional[tuple[ConversationTurns, str, str]]] = ContextVar(
    "aion_turn_holding", default=None
)


@contextmanager
def holding_context(turns: ConversationTurns, context_id: str, task_id: str) -> Iterator[None]:
    """Make the turn of ``task_id`` the one whose writes ``check_turn_holds_context`` checks, in this context.

    Entered before the turn's executor starts, so every task it creates
    inherits it.
    """
    token = _HOLDING.set((turns, context_id, task_id))
    try:
        yield
    finally:
        _HOLDING.reset(token)


async def check_turn_holds_context() -> None:
    """Stop a turn that is about to write its context's framework state after losing the context.

    Outside a turn that took its context - a write of the server's own, a
    task of an executable extension - nothing is checked.

    Raises:
        ContextTakenError: Another turn holds the context.
    """
    holding = _HOLDING.get()
    if holding is None:
        return
    turns, context_id, task_id = holding
    if not await turns.holds(context_id, task_id):
        logger.warning(
            "The turn of task %s is stopped before it writes context %s: another turn holds the context",
            task_id,
            context_id,
        )
        raise ContextTakenError(context_id, task_id)
