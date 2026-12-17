"""One turn at a time in a context, over the in-process reservations: taking, releasing, and the check before a write."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from a2a.server.context import ServerCallContext
from a2a.types import Task, TaskState, TaskStatus

from aion.server.tasks.admission import ContextHolder, InMemoryContextAdmission
from aion.server.tasks.stores.in_memory_task_store import InMemoryTaskStore
from aion.server.tasks.turns import (
    LEFT_TURN_SECONDS,
    ContextTakenError,
    ConversationTurns,
    TurnTake,
    check_turn_holds_context,
    holding_context,
)

CONTEXT = "ctx"


@pytest.fixture
async def tasks() -> InMemoryTaskStore:
    return InMemoryTaskStore()


@pytest.fixture
async def admission(tasks) -> InMemoryContextAdmission:
    admission = InMemoryContextAdmission(tasks)
    assert await admission.admit(CONTEXT, ContextHolder.private("alice"), "alice")
    return admission


@pytest.fixture
def turns(admission) -> ConversationTurns:
    return ConversationTurns(admission)


async def store(tasks: InMemoryTaskStore, task_id: str, state: TaskState) -> None:
    await tasks.save(Task(id=task_id, context_id=CONTEXT, status=TaskStatus(state=state)), ServerCallContext())


async def holder(admission: InMemoryContextAdmission) -> str | None:
    return (await admission.turn(CONTEXT)).task_id


TAKEN = TurnTake(wrote=True)
HELD = TurnTake()


async def test_a_free_context_is_taken_and_another_task_is_refused_with_the_holder(turns, admission, tasks) -> None:
    await store(tasks, "t1", TaskState.TASK_STATE_WORKING)

    assert await turns.take(CONTEXT, "t1") == TAKEN
    assert await turns.take(CONTEXT, "t2") == TurnTake(refused_by="t1")
    assert await holder(admission) == "t1"


async def test_the_holding_task_takes_its_context_again_without_a_write(turns, admission, tasks) -> None:
    await store(tasks, "t1", TaskState.TASK_STATE_WORKING)
    await turns.take(CONTEXT, "t1")
    taken_at = admission.entries[CONTEXT].turn_taken_at

    assert await turns.take(CONTEXT, "t1") == HELD
    assert admission.entries[CONTEXT].turn_taken_at == taken_at


@pytest.mark.parametrize(
    "state",
    [
        TaskState.TASK_STATE_COMPLETED,
        TaskState.TASK_STATE_FAILED,
        TaskState.TASK_STATE_CANCELED,
        TaskState.TASK_STATE_REJECTED,
    ],
    ids=TaskState.Name,
)
async def test_a_context_whose_holding_task_ended_is_free(turns, admission, tasks, state) -> None:
    await turns.take(CONTEXT, "t1")
    await store(tasks, "t1", state)

    assert await turns.take(CONTEXT, "t2") == TAKEN
    assert await holder(admission) == "t2"


@pytest.mark.parametrize(
    "state",
    [TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_INPUT_REQUIRED, TaskState.TASK_STATE_SUBMITTED],
    ids=TaskState.Name,
)
async def test_a_context_whose_holding_task_has_no_outcome_stays_held(turns, tasks, state) -> None:
    """A task waiting for input frees its context when its turn ends, or once its turn is a minute old."""
    await turns.take(CONTEXT, "t1")
    await store(tasks, "t1", state)

    assert await turns.take(CONTEXT, "t2") == TurnTake(refused_by="t1")


async def test_a_turn_whose_task_was_never_stored_holds_the_context_for_a_minute(turns, admission) -> None:
    await turns.take(CONTEXT, "t1")
    assert await turns.take(CONTEXT, "t2") == TurnTake(refused_by="t1")

    admission.entries[CONTEXT].turn_taken_at -= timedelta(seconds=LEFT_TURN_SECONDS)

    assert await turns.take(CONTEXT, "t2") == TAKEN


@pytest.mark.parametrize(
    "state", [TaskState.TASK_STATE_INPUT_REQUIRED, TaskState.TASK_STATE_AUTH_REQUIRED], ids=TaskState.Name
)
async def test_a_turn_left_holding_the_context_of_a_waiting_task_holds_it_for_a_minute(
        turns, admission, tasks, state
) -> None:
    """The turn that asked did not release the context: it frees itself once the turn is a minute old."""
    await turns.take(CONTEXT, "t1")
    await store(tasks, "t1", state)
    admission.entries[CONTEXT].turn_taken_at -= timedelta(seconds=LEFT_TURN_SECONDS)

    assert await turns.take(CONTEXT, "t2") == TAKEN
    assert await holder(admission) == "t2"


async def test_a_working_task_holds_its_context_however_old_its_turn(turns, admission, tasks) -> None:
    await turns.take(CONTEXT, "t1")
    await store(tasks, "t1", TaskState.TASK_STATE_WORKING)
    admission.entries[CONTEXT].turn_taken_at -= timedelta(hours=1)

    assert await turns.take(CONTEXT, "t2") == TurnTake(refused_by="t1")


async def test_the_reply_to_a_waiting_task_left_holding_the_context_takes_it_again(turns, admission, tasks) -> None:
    """With a new time, so no other message takes the context before the reply's turn starts."""
    await turns.take(CONTEXT, "t1")
    await store(tasks, "t1", TaskState.TASK_STATE_INPUT_REQUIRED)
    admission.entries[CONTEXT].turn_taken_at -= timedelta(hours=1)

    assert await turns.take(CONTEXT, "t1") == TAKEN
    assert (await admission.turn(CONTEXT)).age < LEFT_TURN_SECONDS
    assert await turns.take(CONTEXT, "t2") == TurnTake(refused_by="t1")


async def test_the_reply_to_a_waiting_task_holding_the_context_a_moment_writes_nothing(turns, admission, tasks) -> None:
    await turns.take(CONTEXT, "t1")
    await store(tasks, "t1", TaskState.TASK_STATE_INPUT_REQUIRED)
    taken_at = admission.entries[CONTEXT].turn_taken_at

    assert await turns.take(CONTEXT, "t1") == HELD
    assert admission.entries[CONTEXT].turn_taken_at == taken_at


async def test_of_concurrent_tasks_one_takes_the_context(turns, admission) -> None:
    taken = await asyncio.gather(*(turns.take(CONTEXT, f"t{index}") for index in range(8)))

    winners = [f"t{index}" for index, take in enumerate(taken) if take == TAKEN]
    assert len(winners) == 1
    assert await holder(admission) == winners[0]
    assert {take.refused_by for take in taken if take != TAKEN} == {winners[0]}


class _ChangedAfterRead(InMemoryContextAdmission):
    """Reservations whose turn changes right after the first reads, before the take's write.

    ``changes`` are the holders the turn passes to, one after each read, as a
    turn ending or another message taking the context on another server does.
    """

    def __init__(self, tasks, changes: list[str | None]) -> None:
        super().__init__(tasks)
        self.changes = list(changes)

    async def turn(self, context_id: str):
        mark = await super().turn(context_id)
        if self.changes:
            entry = self.entries[context_id]
            entry.turn_task_id = self.changes.pop(0)
        return mark


async def _changing(tasks, changes: list[str | None]) -> tuple[ConversationTurns, _ChangedAfterRead]:
    admission = _ChangedAfterRead(tasks, [])
    assert await admission.admit(CONTEXT, ContextHolder.private("alice"), "alice")
    assert await ConversationTurns(admission).take(CONTEXT, "t1") == TAKEN
    await store(tasks, "t1", TaskState.TASK_STATE_CANCELED)
    admission.changes = list(changes)
    return ConversationTurns(admission), admission


async def test_a_context_released_between_the_read_and_the_write_is_taken(tasks) -> None:
    """The cancelled turn ends and releases the context as another message takes it: the message gets it."""
    turns, admission = await _changing(tasks, [None])

    assert await turns.take(CONTEXT, "t2") == TAKEN
    assert await holder(admission) == "t2"


async def test_a_context_another_turn_took_between_the_read_and_the_write_is_refused_with_it(tasks) -> None:
    await store(tasks, "t3", TaskState.TASK_STATE_WORKING)
    turns, admission = await _changing(tasks, ["t3"])

    assert await turns.take(CONTEXT, "t2") == TurnTake(refused_by="t3")
    assert await holder(admission) == "t3"


async def test_a_turn_that_changes_on_every_read_is_refused_without_a_holder(tasks) -> None:
    """A take reads and writes a bounded number of times; the context is free, but kept changing hands."""
    turns, _ = await _changing(tasks, [None, "t1", None])

    assert await turns.take(CONTEXT, "t2") == TurnTake(refused_by="")


async def test_a_turn_releases_its_context_as_it_ends(turns, admission) -> None:
    await turns.take(CONTEXT, "t1")
    assert await turns.begin(CONTEXT, "t1")

    await turns.end(CONTEXT, "t1")

    assert await holder(admission) is None
    assert admission.entries[CONTEXT].turn_taken_at is None


async def test_a_turn_queued_behind_its_tasks_turn_takes_the_context_again_as_it_starts(turns, admission) -> None:
    await turns.take(CONTEXT, "t1")
    assert await turns.begin(CONTEXT, "t1")
    assert await turns.take(CONTEXT, "t1") == HELD

    await turns.end(CONTEXT, "t1")
    assert await turns.begin(CONTEXT, "t1")

    assert await holder(admission) == "t1"


async def test_a_turn_does_not_start_when_another_task_took_its_context(turns, admission) -> None:
    await turns.take(CONTEXT, "t1")
    await admission.swap_turn(CONTEXT, "t1", "t2")

    assert not await turns.begin(CONTEXT, "t1")
    assert await holder(admission) == "t2"


async def test_a_turn_releases_only_its_own_context(turns, admission) -> None:
    await turns.take(CONTEXT, "t1")
    assert await turns.begin(CONTEXT, "t1")
    await admission.swap_turn(CONTEXT, "t1", "t2")

    await turns.end(CONTEXT, "t1")

    assert await holder(admission) == "t2"


async def test_a_context_nothing_was_admitted_into_is_never_refused(turns, admission) -> None:
    assert await admission.turn("elsewhere") is None

    assert await turns.take("elsewhere", "t1") == HELD
    assert await turns.take("elsewhere", "t2") == HELD
    assert await turns.holds("elsewhere", "t2")


async def test_a_deleted_context_reserved_afresh_has_no_turn(turns, admission) -> None:
    await turns.take(CONTEXT, "t1")
    admission.entries[CONTEXT].state = "deleted"

    assert await admission.admit(CONTEXT, ContextHolder.private("bob"), "bob")

    assert await holder(admission) is None


async def test_a_write_of_a_turn_that_holds_its_context_goes_ahead(turns) -> None:
    await turns.take(CONTEXT, "t1")

    with holding_context(turns, CONTEXT, "t1"):
        await check_turn_holds_context()


async def test_a_write_of_a_turn_that_lost_its_context_is_stopped(turns, admission, caplog) -> None:
    await turns.take(CONTEXT, "t1")
    await admission.swap_turn(CONTEXT, "t1", "t2")

    with holding_context(turns, CONTEXT, "t1"), pytest.raises(ContextTakenError) as raised:
        await check_turn_holds_context()

    assert raised.value.public_reason
    assert "is stopped before it writes context ctx" in caplog.text


async def test_a_write_outside_a_turn_is_not_checked(turns, admission) -> None:
    await turns.take(CONTEXT, "t2")

    await check_turn_holds_context()
