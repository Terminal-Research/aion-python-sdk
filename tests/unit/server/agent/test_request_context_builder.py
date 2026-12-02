"""Tests for AionRequestContextBuilder: the waiting task a message continues, the context it builds, and the turn it takes."""

import pytest
from unittest.mock import AsyncMock, MagicMock
from a2a.server.context import ServerCallContext, User
from a2a.types import Message, Role, SendMessageRequest, Task, TaskState, TaskStatus

from a2a.utils.errors import InvalidParamsError

from aion.core.a2a import codes
from aion.server.agent.execution.request_context_builder import AionRequestContextBuilder
from aion.server.tasks.admission import ContextHolder, InMemoryContextAdmission
from aion.server.tasks.stores.base_task_store import BaseTaskStore
from aion.server.tasks.turns import TAKEN_TURN_STATE_KEY, TAKES_TURN_STATE_KEY, ConversationTurns


def _make_task(state: TaskState) -> Task:
    return Task(id="task-1", context_id="ctx-1", status=TaskStatus(state=state))


def _make_store(last_task: Task | None) -> BaseTaskStore:
    store = MagicMock(spec=BaseTaskStore)
    store.get_context_last_routed_task = AsyncMock(return_value=last_task)
    return store


class _AuthenticatedUser(User):
    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return "caller-123"


def _context() -> ServerCallContext:
    return ServerCallContext(user=_AuthenticatedUser())


class TestFindInterruptedTask:
    @pytest.fixture
    def builder(self):
        return AionRequestContextBuilder(task_store=_make_store(None))

    async def test_returns_none_when_no_task_exists(self):
        """No prior task for the context — should return None, not raise TypeError."""
        store = _make_store(None)
        builder = AionRequestContextBuilder(task_store=store)
        context = _context()
        result = await builder.interrupted_task("ctx-new", context)
        assert result is None
        store.get_context_last_routed_task.assert_awaited_once_with(
            context_id="ctx-new",
            routed_extension=None,
            context=context,
        )

    async def test_returns_none_when_task_not_interrupted(self):
        """Task exists but is completed — should return None."""
        store = _make_store(_make_task(TaskState.TASK_STATE_COMPLETED))
        builder = AionRequestContextBuilder(task_store=store)
        result = await builder.interrupted_task(
            "ctx-1",
            _context(),
        )
        assert result is None

    async def test_returns_task_when_interrupted(self):
        """Task exists and is interrupted — should return it."""
        task = _make_task(TaskState.TASK_STATE_INPUT_REQUIRED)
        store = _make_store(task)
        builder = AionRequestContextBuilder(task_store=store)
        result = await builder.interrupted_task(
            "ctx-1",
            _context(),
        )
        assert result is task

    async def test_returns_none_when_no_task_store(self):
        """No task store configured — should return None."""
        builder = AionRequestContextBuilder(task_store=None)
        result = await builder.interrupted_task(
            "ctx-1",
            _context(),
        )
        assert result is None

    async def test_an_unauthenticated_caller_resumes_through_its_own_owner(self):
        """Who may see a task is the store's owner filter, not ``is_authenticated``."""
        interrupted = _make_task(TaskState.TASK_STATE_INPUT_REQUIRED)
        store = _make_store(interrupted)
        builder = AionRequestContextBuilder(task_store=store)
        context = ServerCallContext()

        result = await builder.interrupted_task("ctx-1", context)

        assert result is interrupted
        store.get_context_last_routed_task.assert_awaited_once_with(
            context_id="ctx-1", routed_extension=None, context=context
        )

    async def test_only_a_task_of_the_addressed_handler_is_searched(self):
        """A toolkit's directive looks for that toolkit's waiting task, not the framework adapter's."""
        store = _make_store(None)
        builder = AionRequestContextBuilder(task_store=store)
        context = _context()

        await builder.interrupted_task("ctx-1", context, "https://example.invalid/toolkits/a")

        store.get_context_last_routed_task.assert_awaited_once_with(
            context_id="ctx-1", routed_extension="https://example.invalid/toolkits/a", context=context
        )


async def test_build_takes_the_task_id_as_given_and_discovers_nothing():
    """The request handler has already made a continuing message name its task."""
    store = _make_store(_make_task(TaskState.TASK_STATE_INPUT_REQUIRED))
    builder = AionRequestContextBuilder(task_store=store)
    params = SendMessageRequest(message=Message(message_id="m-1", role=Role.ROLE_USER, context_id="ctx-1"))

    built = await builder.build(_context(), params=params, task_id=None, context_id="ctx-1")

    assert built.task_id != "task-1"
    store.get_context_last_routed_task.assert_not_awaited()


class TestTakingTheContext:
    """A message the request handler admitted as a framework turn takes its context in ``build``."""

    @staticmethod
    async def _turns() -> tuple[ConversationTurns, InMemoryContextAdmission]:
        admission = InMemoryContextAdmission()
        assert await admission.admit("ctx-1", ContextHolder.private("caller-123"), "caller-123")
        return ConversationTurns(admission), admission

    @staticmethod
    def _builder(turns: ConversationTurns, own: Task | None = None) -> AionRequestContextBuilder:
        store = _make_store(None)
        store.get = AsyncMock(return_value=own)
        return AionRequestContextBuilder(task_store=store, turns=turns)

    @staticmethod
    def _turn_context() -> ServerCallContext:
        context = _context()
        context.state[TAKES_TURN_STATE_KEY] = True
        return context

    @staticmethod
    def _params() -> SendMessageRequest:
        return SendMessageRequest(message=Message(message_id="m-1", role=Role.ROLE_USER, context_id="ctx-1"))

    async def test_a_framework_turn_takes_its_context_for_the_task_it_builds(self):
        turns, admission = await self._turns()
        context = self._turn_context()

        built = await self._builder(turns).build(context, params=self._params(), context_id="ctx-1")

        assert (await admission.turn("ctx-1")).task_id == built.task_id
        assert context.state[TAKEN_TURN_STATE_KEY] == ("ctx-1", built.task_id, True)

    async def test_a_message_not_admitted_as_a_framework_turn_takes_nothing(self):
        turns, admission = await self._turns()
        context = _context()

        await self._builder(turns).build(context, params=self._params(), context_id="ctx-1")

        assert (await admission.turn("ctx-1")).task_id is None
        assert TAKEN_TURN_STATE_KEY not in context.state

    async def test_a_message_into_a_held_context_is_refused_naming_the_callers_own_task(self):
        turns, _ = await self._turns()
        await turns.take("ctx-1", "task-1")
        builder = self._builder(turns, own=_make_task(TaskState.TASK_STATE_WORKING))

        with pytest.raises(InvalidParamsError) as refused:
            await builder.build(self._turn_context(), params=self._params(), context_id="ctx-1")

        assert refused.value.data == {"code": codes.CONTEXT_BUSY, "retryable": "true", "taskId": "task-1"}

    async def test_a_refusal_does_not_name_another_callers_task(self):
        turns, _ = await self._turns()
        await turns.take("ctx-1", "task-1")
        context = self._turn_context()

        with pytest.raises(InvalidParamsError) as refused:
            await self._builder(turns, own=None).build(context, params=self._params(), context_id="ctx-1")

        assert refused.value.data == {"code": codes.CONTEXT_BUSY, "retryable": "true"}
        assert TAKEN_TURN_STATE_KEY not in context.state

    async def test_a_withdrawn_turn_gives_its_context_up(self):
        turns, admission = await self._turns()
        builder = self._builder(turns)
        context = self._turn_context()
        await builder.build(context, params=self._params(), context_id="ctx-1")

        await builder.withdraw_turn(context)

        assert (await admission.turn("ctx-1")).task_id is None
        assert TAKEN_TURN_STATE_KEY not in context.state

    async def test_a_withdrawn_message_leaves_the_context_to_its_tasks_turn(self):
        """A message queued behind its task's turn took nothing, so it gives nothing up."""
        turns, admission = await self._turns()
        await turns.take("ctx-1", "task-1")
        builder = self._builder(turns)
        context = self._turn_context()
        await builder.build(context, params=self._params(), task_id="task-1", context_id="ctx-1")

        await builder.withdraw_turn(context)

        assert (await admission.turn("ctx-1")).task_id == "task-1"
