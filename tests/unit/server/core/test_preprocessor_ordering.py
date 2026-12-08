"""Where preprocessing sits in the request path, and what compensates it.

Preprocessors can have external side effects - storing an attachment into the
organization a request names. That makes their position load-bearing: metadata
that merely parsed has not been accepted, so verification must come first, and
a partially-done preprocessor must be compensated even when it is the one that
raised. The same path marks the messages whose turn takes its context, and
gives the context up when the setup fails after taking it.
"""

from types import SimpleNamespace

import pytest
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.types import Message, Part, Role, SendMessageRequest, Task
from a2a.utils.errors import InvalidParamsError, TaskNotFoundError
from aion.core.constants.a2a import DAEMON_EXTENSION_URI_V1
from aion.core.runtime import aion_a2a_extension_registry
from aion.core.runtime.context import AionRuntimeExtensions
from aion.server.agent.execution.pool import EXTENSION_ROUTE_STATE_KEY
from aion.server.core.app.handlers import AionRequestHandler
from aion.server.tasks.turns import TAKEN_TURN_STATE_KEY, TAKES_TURN_STATE_KEY

ROUTED = "aion:routedExtension"


class SpyPreprocessor:
    """Records what it was handed and, optionally, refuses the request."""

    def __init__(self, name: str = "spy", raises: Exception | None = None) -> None:
        self.name = name
        self._raises = raises
        self.calls: list = []
        self.rollbacks = 0

    async def process(self, request_obj, context) -> None:
        self.calls.append(context)
        if self._raises is not None:
            raise self._raises

    async def rollback(self) -> None:
        self.rollbacks += 1


class RouteRecorder:
    """An executor that routes every request to one extension and records what it was asked."""

    URI = "https://example.invalid/extensions/recorded/1.0.0"

    def __init__(self) -> None:
        self.routed: list = []
        self.continued: list = []

    def route(self, extensions) -> str:
        self.routed.append(extensions)
        return self.URI

    def admit_continuation(self, task) -> None:
        self.continued.append(task)


def handler(*preprocessors, executor: RouteRecorder | None = None) -> AionRequestHandler:
    """An AionRequestHandler with only the fields this path touches.

    Built without ``__init__``: the full constructor wires a task store, an
    executor and a push sender, none of which take part in ordering.
    Admission into the context is recorded in ``admitted`` instead of run,
    and the route of a new task is decided by a ``RouteRecorder``.
    """
    instance = AionRequestHandler.__new__(AionRequestHandler)
    instance._preprocessors = list(preprocessors)
    instance.admitted = 0
    instance.agent_executor = executor or RouteRecorder()
    instance._request_context_builder = None
    instance._abandoned_tasks = None

    async def admit(params, call_context):
        instance.admitted += 1
        task_id = params.message.task_id
        return Task(id=task_id, context_id="ctx-1") if task_id else None

    instance._admit = admit
    return instance


def params() -> SendMessageRequest:
    return SendMessageRequest(message=Message(message_id="m-1", role=Role.ROLE_USER, parts=[Part(text="hello")]))


def call_context() -> SimpleNamespace:
    return SimpleNamespace(requested_extensions=set(), state={})


@pytest.fixture
def accepting_super(monkeypatch):
    """Replace the base handler's setup with a recorder."""
    order: list[str] = []

    async def fake_setup(self, params, call_context):
        order.append("setup")
        return ("active-task", "request-context")

    monkeypatch.setattr(DefaultRequestHandlerV2, "_setup_active_task", fake_setup)
    return order


@pytest.fixture
def failing_super(monkeypatch):
    async def fake_setup(self, params, call_context):
        raise RuntimeError("downstream boom")

    monkeypatch.setattr(DefaultRequestHandlerV2, "_setup_active_task", fake_setup)


class TestOrdering:
    async def test_verification_runs_before_preprocessing(self, accepting_super):
        """A declaration the agent rejects must not reach a side-effecting preprocessor."""
        aion_a2a_extension_registry.reset_to_default()
        spy = SpyPreprocessor()
        request = params()
        request.message.extensions.append(DAEMON_EXTENSION_URI_V1)
        executor = RouteRecorder()

        with pytest.raises(InvalidParamsError):
            await handler(spy, executor=executor)._setup_active_task(request, call_context())

        assert executor.routed == []
        assert spy.calls == []
        assert accepting_super == []

    async def test_the_route_of_a_new_task_is_kept_before_preprocessing(self, accepting_super):
        """The executor a new task goes to is decided once, from the verified extensions, before any side effect."""
        aion_a2a_extension_registry.reset_to_default()
        spy = SpyPreprocessor()
        executor = RouteRecorder()
        context = call_context()

        await handler(spy, executor=executor)._setup_active_task(params(), context)

        [verified] = executor.routed
        assert isinstance(verified, AionRuntimeExtensions)
        assert context.state[EXTENSION_ROUTE_STATE_KEY] == RouteRecorder.URI
        assert len(spy.calls) == 1
        assert accepting_super == ["setup"]

    async def test_a_message_continuing_a_task_keeps_its_route(self, accepting_super):
        """Only a message that starts a task has its route kept; its task's route checks the message."""
        executor = RouteRecorder()
        request = params()
        request.message.task_id = "task-1"
        context = call_context()

        await handler(executor=executor)._setup_active_task(request, context)

        assert EXTENSION_ROUTE_STATE_KEY not in context.state
        assert [task.id for task in executor.continued] == ["task-1"]
        assert accepting_super == ["setup"]

    async def test_a_message_the_builder_hands_to_an_interrupted_task_keeps_its_route(
        self, accepting_super
    ):
        """A message without a task id that continues the addressed executor's waiting task names that task."""
        executor = RouteRecorder()
        instance = handler(executor=executor)
        asked = []

        class Builder:
            async def interrupted_task(self, context_id, call_context, routed_extension):
                asked.append(routed_extension)
                return Task(id="task-9", context_id=context_id) if context_id == "ctx-1" else None

        instance._request_context_builder = Builder()
        request = params()
        request.message.context_id = "ctx-1"
        context = call_context()

        await instance._setup_active_task(request, context)

        assert asked == [RouteRecorder.URI]
        assert EXTENSION_ROUTE_STATE_KEY not in context.state
        assert request.message.task_id == "task-9"
        assert [task.id for task in executor.continued] == ["task-9"]

    async def test_a_refused_continuation_reaches_no_preprocessor_and_no_task(self, accepting_super):
        """A refusal of the message into the task leaves the task and the request untouched."""
        spy = SpyPreprocessor()
        executor = RouteRecorder()

        def refuse(task) -> None:
            raise InvalidParamsError(message="extension unavailable")

        executor.admit_continuation = refuse
        request = params()
        request.message.task_id = "task-1"

        with pytest.raises(InvalidParamsError, match="extension unavailable"):
            await handler(spy, executor=executor)._setup_active_task(request, call_context())

        assert spy.calls == []
        assert accepting_super == []

    async def test_admission_into_the_context_runs_before_anything_else(self, accepting_super):
        """A caller refused the context must not reach verification, preprocessing or setup."""
        spy = SpyPreprocessor()
        refusing = handler(spy)

        async def refuse(params, call_context) -> None:
            raise TaskNotFoundError()

        refusing._admit = refuse
        with pytest.raises(TaskNotFoundError):
            await refusing._setup_active_task(params(), call_context())

        assert spy.calls == []
        assert accepting_super == []

    async def test_preprocessing_runs_before_task_setup(self, accepting_super):
        spy = SpyPreprocessor()
        await handler(spy)._setup_active_task(params(), call_context())

        assert len(spy.calls) == 1
        assert accepting_super == ["setup"]

    async def test_preprocessor_receives_the_verified_projection(self, accepting_super):
        """Not the raw request: the projection is what verification produced."""
        aion_a2a_extension_registry.reset_to_default()
        spy = SpyPreprocessor()

        await handler(spy)._setup_active_task(params(), call_context())

        context = spy.calls[0]
        assert isinstance(context.extensions, AionRuntimeExtensions)

    async def test_header_carried_extensions_reach_the_projection(
        self, accepting_super
    ):
        """Verification must see call_context or every header extension fails here.

        HeaderCollector reads its value from ``call_context.state["headers"]``.
        Without the call context in the declaration, usage attribution - the
        carrier that decides who is billed for a stored file - would be absent
        from the projection on every request.
        """
        from aion.core.constants import (
            AION_USAGE_ATTRIBUTION_HEADER,
            USAGE_ATTRIBUTION_EXTENSION_URI_V1,
        )

        aion_a2a_extension_registry.reset_to_default()
        spy = SpyPreprocessor()
        request = params()
        request.message.extensions.append(USAGE_ATTRIBUTION_EXTENSION_URI_V1)
        context = SimpleNamespace(
            requested_extensions=set(),
            state={"headers": {AION_USAGE_ATTRIBUTION_HEADER: "carrier-1"}},
        )

        await handler(spy)._setup_active_task(request, context)

        extensions = spy.calls[0].extensions
        assert extensions.get(USAGE_ATTRIBUTION_EXTENSION_URI_V1) == "carrier-1"


class TestCompensation:
    async def test_a_failing_preprocessor_is_rolled_back_itself(self, accepting_super):
        """Its batch can be half-done, and only its own rollback knows about it."""
        failing = SpyPreprocessor("failing", raises=InvalidParamsError(message="no"))

        with pytest.raises(InvalidParamsError):
            await handler(failing)._setup_active_task(params(), call_context())

        assert failing.rollbacks == 1

    async def test_earlier_preprocessors_are_rolled_back_in_reverse(
        self, accepting_super
    ):
        order: list[str] = []

        class Ordered(SpyPreprocessor):
            async def rollback(self):
                order.append(self.name)

        first = Ordered("first")
        second = Ordered("second", raises=InvalidParamsError(message="no"))
        third = Ordered("third")

        with pytest.raises(InvalidParamsError):
            await handler(first, second, third)._setup_active_task(
                params(), call_context()
            )

        assert order == ["second", "first"]
        assert third.calls == []

    async def test_downstream_failure_rolls_everything_back(self, failing_super):
        first = SpyPreprocessor("first")
        second = SpyPreprocessor("second")

        with pytest.raises(RuntimeError, match="downstream boom"):
            await handler(first, second)._setup_active_task(params(), call_context())

        assert (first.rollbacks, second.rollbacks) == (1, 1)

    async def test_a_failing_rollback_does_not_mask_the_original_error(
        self, failing_super
    ):
        class BrokenRollback(SpyPreprocessor):
            async def rollback(self):
                raise RuntimeError("rollback boom")

        broken = BrokenRollback("broken")
        other = SpyPreprocessor("other")

        with pytest.raises(RuntimeError, match="downstream boom"):
            await handler(broken, other)._setup_active_task(params(), call_context())

        assert other.rollbacks == 1


class FrameworkRoute(RouteRecorder):
    """An executor that sends every new task to the framework executor."""

    def route(self, extensions) -> None:
        self.routed.append(extensions)
        return None


class TestTheTurnAMessageTakes:
    """A message to the framework executor is marked as one whose turn takes its context."""

    async def test_a_new_task_of_the_framework_executor_takes_a_turn(self, accepting_super):
        context = call_context()

        await handler(executor=FrameworkRoute())._setup_active_task(params(), context)

        assert context.state[TAKES_TURN_STATE_KEY] is True

    async def test_a_new_task_of_an_extension_takes_none(self, accepting_super):
        context = call_context()

        await handler(executor=RouteRecorder())._setup_active_task(params(), context)

        assert TAKES_TURN_STATE_KEY not in context.state

    @pytest.mark.parametrize(("route", "takes"), [(None, True), (RouteRecorder.URI, False)], ids=["framework", "extension"])
    async def test_a_continued_task_takes_a_turn_by_its_route(self, accepting_super, route, takes):
        instance = handler(executor=RouteRecorder())

        async def admit(params, call_context):
            task = Task(id=params.message.task_id, context_id="ctx-1")
            if route is not None:
                task.metadata[ROUTED] = route
            return task

        instance._admit = admit
        request = params()
        request.message.task_id = "task-1"
        context = call_context()

        await instance._setup_active_task(request, context)

        assert (TAKES_TURN_STATE_KEY in context.state) is takes

    async def test_what_an_earlier_request_left_on_the_call_context_is_dropped(self, accepting_super):
        context = call_context()
        context.state[TAKES_TURN_STATE_KEY] = True
        context.state[TAKEN_TURN_STATE_KEY] = ("ctx-0", "task-0", True)

        await handler(executor=RouteRecorder())._setup_active_task(params(), context)

        assert TAKES_TURN_STATE_KEY not in context.state
        assert TAKEN_TURN_STATE_KEY not in context.state

    async def test_a_setup_that_fails_gives_the_context_up(self, failing_super):
        instance = handler(executor=FrameworkRoute())
        withdrawn = []

        class Builder:
            async def withdraw_turn(self, call_context):
                withdrawn.append(call_context)

        instance._request_context_builder = Builder()
        context = call_context()

        with pytest.raises(RuntimeError, match="downstream boom"):
            await instance._setup_active_task(params(), context)

        assert withdrawn == [context]
