"""One turn at a time in a conversation, over the A2A wire, on both stores.

The request path is the real one, as ``AppFactory`` wires it: the auth and
context middlewares, ``AionRequestHandler``, ``AionRequestContextBuilder``
and ``AionAgentRequestExecutor`` over a framework executor that answers by
the message text - ``done``, ``ask`` (input required), ``hold`` (working
until released or cancelled, then done) or ``hold ask`` (the same, then
input required). A message that would start a turn while
another turn answers in its context is refused with ``context_busy`` and
creates no task; the refusal names the task that holds the context only to
the caller who owns it. The context is free again once that turn ends, or as
soon as its task is cancelled.

The in-memory run and the PostgreSQL run are the same test, except where a
test is about the database itself: two servers over one database, and the
time a turn's mark is kept for a task that was never stored.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timedelta
from typing import Any, Optional
from unittest.mock import Mock

import httpx
import pytest
import pytest_asyncio
from a2a.server.cluster import DatabaseTaskEventStream
from a2a.types import TaskState, TaskStatus, TaskStatusUpdateEvent
from a2a.utils import DEFAULT_RPC_URL
from sqlalchemy import text
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.routing import Route

from aion.core.a2a import codes
from aion.core.runtime.context.registry import AionRuntimeContextRegistry
from aion.db.postgres.manager import db_manager
from aion.server.agent.execution.context.providers import RequestScopeRuntimeContextProvider
from aion.server.agent.execution.request_context_builder import AionRequestContextBuilder
from aion.server.auth import JwksKeySource, TokenVerifier
from aion.server.core.app.handlers import AionJsonRpcDispatcher, AionRequestHandler
from aion.server.core.middlewares.aion_context import AionContextMiddleware
from aion.server.core.middlewares.auth import AionAuthMiddleware
from aion.server.tasks.admission import InMemoryContextAdmission, PostgresContextAdmission
from aion.server.tasks.contexts import InMemoryContextCatalog, PostgresContextCatalog
from aion.server.tasks.outcomes import ClusterTaskOutcomes
from aion.server.tasks.stores.in_memory_task_store import InMemoryTaskStore
from aion.server.tasks.turns import LEFT_TURN_SECONDS, ConversationTurns

from tests.support.aion_tokens import CLIENT_ID, ISSUER, SigningKey
from tests.support.executors import FakeFrameworkExecutor, request_executor

from .postgres_support import POSTGRES_TEST_URL, prepared_database, stores, truncate

pytestmark = [pytest.mark.asyncio(loop_scope="module")]

SIGNER = SigningKey()
AGENT_ID = "turns-agent"
INVALID_PARAMS = -32602
OUTCOMES = {
    "done": TaskState.TASK_STATE_COMPLETED,
    "ask": TaskState.TASK_STATE_INPUT_REQUIRED,
    "hold": TaskState.TASK_STATE_COMPLETED,
    "hold ask": TaskState.TASK_STATE_INPUT_REQUIRED,
}


class ScriptedFramework:
    """The framework executor's turns: each answers by its message's text."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self._stops: dict[str, asyncio.Event] = {}
        self.executor = FakeFrameworkExecutor(stream=self._turn, cancel=self._cancel)

    @property
    def runs(self) -> int:
        return len(self.executor.calls)

    async def _turn(self, context):
        text = context.get_user_input()
        if text.startswith("hold"):
            yield _status(context, TaskState.TASK_STATE_WORKING)
            stop = self._stops.setdefault(context.task_id, asyncio.Event())
            released = asyncio.ensure_future(self.release.wait())
            stopped = asyncio.ensure_future(stop.wait())
            await asyncio.wait({released, stopped}, return_when=asyncio.FIRST_COMPLETED)
            released.cancel()
            stopped.cancel()
            if stop.is_set():
                return
        yield _status(context, OUTCOMES[text])

    async def _cancel(self, config, within) -> None:
        self._stops.setdefault(config.task_id, asyncio.Event()).set()


def _status(context, state: int) -> TaskStatusUpdateEvent:
    return TaskStatusUpdateEvent(task_id=context.task_id, context_id=context.context_id, status=TaskStatus(state=state))


class TurnsServer:
    """One server of the agent on the ``kind`` of store, its turns holding their contexts."""

    def __init__(self, kind: str) -> None:
        if kind == "memory":
            store = InMemoryTaskStore()
            handler_store, event_stream, outcomes = store, None, None
            admission = InMemoryContextAdmission(store)
            catalog = InMemoryContextCatalog(store, admission)
        else:
            store, handler_store = stores(AGENT_ID)
            event_stream = DatabaseTaskEventStream(db_manager.get_engine(), create_table=False, poll_interval_s=0.05)
            outcomes = ClusterTaskOutcomes(handler_store, event_stream)
            admission = PostgresContextAdmission(AGENT_ID, db_manager)
            catalog = PostgresContextCatalog(AGENT_ID, db_manager)
        self.admission = admission
        self.framework = ScriptedFramework()
        turns = ConversationTurns(admission)
        card = Mock()
        card.capabilities.streaming = True
        card.capabilities.push_notifications = False
        self.handler = AionRequestHandler(
            agent_executor=request_executor(self.framework.executor, outcomes=outcomes, turns=turns, agent_id=AGENT_ID),
            task_store=handler_store,
            event_stream=event_stream,
            agent_card=card,
            admission=admission,
            context_catalog=catalog,
            request_context_builder=AionRequestContextBuilder(
                task_store=store, auto_discover_interrupted_task=True, turns=turns
            ),
        )
        keys = JwksKeySource(
            "https://api.aion.example/runtime/a2a/verification-keys",
            client=httpx.AsyncClient(
                transport=httpx.MockTransport(lambda request: httpx.Response(200, json=SIGNER.jwks()))
            ),
        )
        verifier = TokenVerifier(keys, issuer=ISSUER, invocation_audience=CLIENT_ID)
        app = Starlette(
            routes=[
                Route(
                    DEFAULT_RPC_URL,
                    endpoint=AionJsonRpcDispatcher(request_handler=self.handler).handle_requests,
                    methods=["POST"],
                )
            ],
            middleware=[Middleware(AionAuthMiddleware, verifier=verifier), Middleware(AionContextMiddleware)],
        )
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async def rpc(self, method: str, params: dict[str, Any], token: str) -> Any:
        """One JSON-RPC call: the response object, or every event of a stream."""
        body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params}
        response = await asyncio.wait_for(
            self.client.post(
                DEFAULT_RPC_URL,
                json=body,
                headers={"A2A-Version": "1.0", "Authorization": f"Bearer {token}"},
            ),
            timeout=20,
        )
        if response.headers.get("content-type", "").startswith("text/event-stream"):
            return [
                json.loads(line[len("data:"):])
                for chunk in response.text.split("\n\n")
                for line in chunk.splitlines()
                if line.startswith("data:")
            ]
        return response.json()

    async def send(
            self,
            text_: str,
            context_id: str,
            token: str,
            *,
            task_id: Optional[str] = None,
            method: str = "SendMessage",
            at_once: bool = False,
    ) -> Any:
        """Send ``text_`` into the context; ``at_once`` answers with the task as soon as it exists."""
        message = {"messageId": uuid.uuid4().hex, "contextId": context_id, "role": "ROLE_USER", "parts": [{"text": text_}]}
        if task_id:
            message["taskId"] = task_id
        params: dict[str, Any] = {"message": message}
        if at_once:
            params["configuration"] = {"returnImmediately": True}
        return await self.rpc(method, params, token)

    async def hold(self, context_id: str, token: str, text_: str = "hold") -> str:
        """Start a turn that works until released or cancelled; its task's id."""
        task = (await self.send(text_, context_id, token, at_once=True))["result"]["task"]
        return task["id"]

    async def holder(self, context_id: str) -> Optional[str]:
        return (await self.admission.turn(context_id)).task_id

    async def leave(self, context_id: str, task_id: str, age: float) -> None:
        """Leave the turn of ``task_id`` holding the context, as a turn that did not release it, ``age`` seconds ago."""
        assert await self.admission.swap_turn(context_id, None, task_id)
        if isinstance(self.admission, InMemoryContextAdmission):
            self.admission.entries[context_id].turn_taken_at -= timedelta(seconds=age)
            return
        async with db_manager.get_session() as session:
            await session.execute(
                text(
                    "UPDATE context_reservations SET turn_taken_at = clock_timestamp() - make_interval(secs => :age) "
                    "WHERE context_id = :context"
                ),
                {"age": age, "context": context_id},
            )
            await session.commit()

    async def aclose(self) -> None:
        self.framework.release.set()
        await self.client.aclose()
        await self.handler._active_task_registry.aclose()


def _session() -> str:
    return SIGNER.session_token(str(uuid.uuid4()))


def _task_of(response: Any) -> dict:
    if isinstance(response, list):
        response = response[-1]
    assert "error" not in response, response
    return response["result"].get("task") or response["result"]


def _refusal(response: Any) -> tuple[int, dict[str, str]]:
    """The error code and the ``ErrorInfo`` metadata of a refusal, unary or streamed."""
    if isinstance(response, list):
        [response] = response
    assert "result" not in response, response
    error = response["error"]
    return error["code"], error["data"][0]["metadata"]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def _database():
    if not POSTGRES_TEST_URL:
        yield None
        return
    async with prepared_database() as manager:
        yield manager


@pytest.fixture(autouse=True)
def runtime_provider():
    """The request-scoped runtime context provider the server installs at startup."""
    AionRuntimeContextRegistry.set_provider(RequestScopeRuntimeContextProvider())
    yield
    AionRuntimeContextRegistry.clear_provider()


async def _built(kind: str, database, *, fresh: bool = True) -> TurnsServer:
    if kind == "postgres":
        if database is None:
            pytest.skip("POSTGRES_TEST_URL is not set")
        if fresh:
            await truncate()
    return TurnsServer(kind)


@pytest_asyncio.fixture(params=["memory", "postgres"], loop_scope="module")
async def server(request, _database):
    built = await _built(request.param, _database)
    yield built
    await built.aclose()


@pytest.mark.parametrize("method", ["SendMessage", "SendStreamingMessage"])
async def test_a_message_while_another_turn_answers_is_refused_busy_and_creates_nothing(server, method) -> None:
    alice, context_id = _session(), str(uuid.uuid4())
    holding = await server.hold(context_id, alice)
    runs = server.framework.runs

    code, data = _refusal(await server.send("done", context_id, alice, method=method))

    assert code == INVALID_PARAMS
    assert data == {"code": codes.CONTEXT_BUSY, "retryable": "true", "taskId": holding}
    assert server.framework.runs == runs
    listed = (await server.rpc("ListTasks", {"contextId": context_id}, alice))["result"].get("tasks", [])
    assert [task["id"] for task in listed] == [holding]


async def test_another_participant_is_not_told_which_task_holds_the_conversation(server) -> None:
    alice, bob, context_id = SIGNER.invocation_token(str(uuid.uuid4())), SIGNER.invocation_token(str(uuid.uuid4())), str(uuid.uuid4())
    await server.hold(context_id, alice)

    code, data = _refusal(await server.send("done", context_id, bob))

    assert code == INVALID_PARAMS
    assert data == {"code": codes.CONTEXT_BUSY, "retryable": "true"}


async def test_the_conversation_is_free_again_once_the_turn_ends(server) -> None:
    alice, context_id = _session(), str(uuid.uuid4())
    holding = await server.hold(context_id, alice)
    server.framework.release.set()
    await _ended(server, holding, alice, "TASK_STATE_COMPLETED")

    answer = _task_of(await server.send("done", context_id, alice))

    assert answer["status"]["state"] == "TASK_STATE_COMPLETED"
    assert await server.holder(context_id) is None


async def test_a_cancel_frees_the_conversation_for_the_next_message_at_once(server) -> None:
    alice, context_id = _session(), str(uuid.uuid4())
    holding = await server.hold(context_id, alice)

    cancelled = (await server.rpc("CancelTask", {"id": holding}, alice))["result"]
    answer = _task_of(await server.send("done", context_id, alice))

    assert cancelled["status"]["state"] == "TASK_STATE_CANCELED"
    assert answer["status"]["state"] == "TASK_STATE_COMPLETED"
    assert answer["id"] != holding


async def test_a_reply_to_a_question_takes_the_conversation_as_the_tasks_next_turn(server) -> None:
    alice, context_id = _session(), str(uuid.uuid4())
    asked = _task_of(await server.send("ask", context_id, alice))
    assert asked["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    assert await server.holder(context_id) is None

    answered = _task_of(await server.send("done", context_id, alice))

    assert answered["id"] == asked["id"]
    assert answered["status"]["state"] == "TASK_STATE_COMPLETED"
    assert await server.holder(context_id) is None


@pytest.mark.parametrize(("age", "free"), [(LEFT_TURN_SECONDS + 1, True), (5, False)], ids=["old", "recent"])
async def test_a_question_left_holding_the_conversation_holds_it_for_a_minute(server, age, free) -> None:
    """The turn that asked did not release the context: another participant gets in once it is a minute old."""
    alice, bob, context_id = SIGNER.invocation_token(str(uuid.uuid4())), SIGNER.invocation_token(str(uuid.uuid4())), str(uuid.uuid4())
    asked = _task_of(await server.send("ask", context_id, alice))
    await server.leave(context_id, asked["id"], age)

    answer = await server.send("done", context_id, bob)

    if free:
        assert _task_of(answer)["status"]["state"] == "TASK_STATE_COMPLETED"
    else:
        assert _refusal(answer)[1] == {"code": codes.CONTEXT_BUSY, "retryable": "true"}


async def test_the_reply_to_a_question_left_holding_the_conversation_runs(server) -> None:
    alice, context_id = _session(), str(uuid.uuid4())
    asked = _task_of(await server.send("ask", context_id, alice))
    await server.leave(context_id, asked["id"], LEFT_TURN_SECONDS + 1)

    answered = _task_of(await server.send("done", context_id, alice))

    assert answered["id"] == asked["id"]
    assert answered["status"]["state"] == "TASK_STATE_COMPLETED"
    assert await server.holder(context_id) is None


async def test_a_message_into_the_running_task_is_not_refused_as_busy(server) -> None:
    """It is that task's next turn, which a2a-sdk queues behind the running one."""
    alice, context_id = _session(), str(uuid.uuid4())
    holding = await server.hold(context_id, alice)
    queued = asyncio.create_task(server.send("done", context_id, alice, task_id=holding))
    await asyncio.sleep(0.2)
    assert not queued.done()

    server.framework.release.set()
    answer = _task_of(await queued)

    assert answer["id"] == holding
    await _ended(server, holding, alice, "TASK_STATE_COMPLETED")


async def _ended(server: TurnsServer, task_id: str, token: str, state: str) -> None:
    """Wait until the task is in ``state`` and its turn released the context; fails after five seconds."""
    for _ in range(100):
        task = (await server.rpc("GetTask", {"id": task_id}, token))["result"]
        holder = await server.holder(task["contextId"])
        if task["status"]["state"] == state and holder is None:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"task {task_id} did not end as {state}: it is {task['status']['state']}, the context's turn is {holder}"
    )


# -- PostgreSQL only -------------------------------------------------------------------


@pytest_asyncio.fixture(loop_scope="module")
async def two_servers(_database):
    first = await _built("postgres", _database)
    second = await _built("postgres", _database, fresh=False)
    yield first, second
    await first.aclose()
    await second.aclose()


async def test_a_turn_on_one_server_holds_the_conversation_on_every_server(two_servers) -> None:
    first, second = two_servers
    alice, context_id = _session(), str(uuid.uuid4())
    holding = await first.hold(context_id, alice)

    code, data = _refusal(await second.send("done", context_id, alice))

    assert (code, data["code"], data["taskId"]) == (INVALID_PARAMS, codes.CONTEXT_BUSY, holding)
    assert second.framework.runs == 0


async def test_a_cancel_on_another_server_frees_the_conversation_at_once(two_servers) -> None:
    first, second = two_servers
    alice, context_id = _session(), str(uuid.uuid4())
    holding = await first.hold(context_id, alice)

    cancelled = _task_of(await second.rpc("CancelTask", {"id": holding}, alice))
    answer = _task_of(await second.send("done", context_id, alice))

    assert cancelled["status"]["state"] == "TASK_STATE_CANCELED"
    assert answer["status"]["state"] == "TASK_STATE_COMPLETED"


async def test_of_concurrent_messages_on_two_servers_one_starts_a_turn(two_servers) -> None:
    first, second = two_servers
    alice, context_id = _session(), str(uuid.uuid4())
    # The context is reserved first, so both messages race only for the turn.
    _task_of(await first.send("done", context_id, alice))

    answers = await asyncio.gather(
        first.send("hold", context_id, alice, at_once=True),
        second.send("hold", context_id, alice, at_once=True),
    )

    refused = [answer for answer in answers if "error" in answer]
    assert len(refused) == 1
    assert _refusal(refused[0])[1]["code"] == codes.CONTEXT_BUSY


@pytest.mark.parametrize(("age", "free"), [(LEFT_TURN_SECONDS + 1, True), (5, False)], ids=["old", "recent"])
async def test_a_turn_whose_task_was_never_stored_holds_the_conversation_for_a_minute(two_servers, age, free) -> None:
    first, _ = two_servers
    alice, context_id = _session(), str(uuid.uuid4())
    _task_of(await first.send("done", context_id, alice))
    async with db_manager.get_session() as session:
        await session.execute(
            text(
                "UPDATE context_reservations SET turn_task_id = :task, "
                "turn_taken_at = clock_timestamp() - make_interval(secs => :age) WHERE context_id = :context"
            ),
            {"task": str(uuid.uuid4()), "age": age, "context": context_id},
        )
        await session.commit()

    answer = await first.send("done", context_id, alice)

    if free:
        assert _task_of(answer)["status"]["state"] == "TASK_STATE_COMPLETED"
    else:
        assert _refusal(answer)[1] == {"code": codes.CONTEXT_BUSY, "retryable": "true"}
