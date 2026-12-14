"""An unexpected server error reaches a JSON-RPC client as a bare ``Internal error``.

A failure the server did not plan for - here the task store losing its
database - carries text meant for whoever runs the server: the database's
address and user, the SQL statement and its parameters, the caller's email
among them. Every A2A method answers it the same way, on A2A 1.0 and 0.3,
in a plain response and inside a stream: ``-32603`` with ``Internal error``
and nothing of the exception. The exception itself goes to the server log,
traceback included.

An error raised on purpose for the client keeps its text: an A2A error such
as ``TaskNotFoundError``, and an ``InternalError`` raised with a message of
its own.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
import sqlalchemy.exc
from a2a.types import Task, TaskState, TaskStatus
from a2a.utils.errors import InternalError
from starlette.authentication import AuthCredentials, AuthenticationBackend, SimpleUser
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware

from aion.server.core.middlewares.aion_context import AionContextMiddleware

from .jsonrpc_harness import A2A_V03, TASK_NOT_FOUND, JsonRpcServer, serving, task_of

pytestmark = [pytest.mark.asyncio(loop_scope="module")]

INTERNAL_ERROR = -32603
SECRETS = ("db.internal", "10.0.0.5", "SELECT", "alice@example.com", "password authentication")


class _HeaderAuth(AuthenticationBackend):
    """The user named in ``X-Test-User``; nothing but the test reaches this app."""

    async def authenticate(self, conn):
        name = conn.headers.get("x-test-user")
        if not name:
            return None
        return AuthCredentials(["authenticated"]), SimpleUser(name)


_MIDDLEWARE = [
    Middleware(AuthenticationMiddleware, backend=_HeaderAuth()),
    Middleware(AionContextMiddleware),
]
_ALICE = {"X-Test-User": "alice@example.com"}


def _database_down() -> sqlalchemy.exc.OperationalError:
    return sqlalchemy.exc.OperationalError(
        "SELECT tasks.id, tasks.state FROM tasks "
        "WHERE tasks.id = %(id)s AND tasks.owner_scope = %(owner_scope)s",
        {"id": "5f1c", "owner_scope": "alice@example.com"},
        Exception(
            'connection to server at "db.internal" (10.0.0.5), port 5432 failed: '
            'FATAL:  password authentication failed for user "aion"'
        ),
    )


async def _failing_get(*args: Any, **kwargs: Any) -> Any:
    raise _database_down()


@pytest_asyncio.fixture(loop_scope="module")
async def server() -> AsyncIterator[JsonRpcServer]:
    async with serving("memory", None, _MIDDLEWARE) as built:
        yield built


async def _started_task(server: JsonRpcServer) -> tuple[str, str]:
    context_id = str(uuid.uuid4())
    task = task_of(await server.send("ask", context_id, headers=_ALICE))
    return context_id, task["id"]


def _message(context_id: str, task_id: str) -> dict[str, Any]:
    return {
        "messageId": uuid.uuid4().hex,
        "contextId": context_id,
        "taskId": task_id,
        "role": "ROLE_USER",
        "parts": [{"text": "done"}],
    }


def _message_v03(context_id: str, task_id: str) -> dict[str, Any]:
    return {
        "kind": "message",
        "messageId": uuid.uuid4().hex,
        "contextId": context_id,
        "taskId": task_id,
        "role": "user",
        "parts": [{"kind": "text", "text": "done"}],
    }


def _assert_bare_internal_error(response: dict | list) -> None:
    """The response, or the last event of a stream, is ``-32603`` with nothing of the cause."""
    if isinstance(response, list):
        response = response[-1]
    error = response["error"]
    assert error["code"] == INTERNAL_ERROR, response
    assert error["message"] == "Internal error", response
    leaked = [secret for secret in SECRETS if secret in str(response)]
    assert not leaked, response


def _logged_causes(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The ERROR records carrying the database error as their exception, cause or context."""

    def carries(error: BaseException | None) -> bool:
        while error is not None:
            if isinstance(error, sqlalchemy.exc.OperationalError):
                return True
            error = error.__cause__ or error.__context__
        return False

    return [
        record
        for record in caplog.records
        if record.levelno >= logging.ERROR and record.exc_info and carries(record.exc_info[1])
    ]


@pytest.mark.parametrize(
    ("method", "version", "params"),
    [
        ("SendMessage", "1.0", lambda c, t: {"message": _message(c, t)}),
        ("SendStreamingMessage", "1.0", lambda c, t: {"message": _message(c, t)}),
        ("GetTask", "1.0", lambda c, t: {"id": t}),
        ("SubscribeToTask", "1.0", lambda c, t: {"id": t}),
        ("CancelTask", "1.0", lambda c, t: {"id": t}),
        ("message/send", A2A_V03, lambda c, t: {"message": _message_v03(c, t)}),
        ("message/stream", A2A_V03, lambda c, t: {"message": _message_v03(c, t)}),
        ("tasks/get", A2A_V03, lambda c, t: {"id": t}),
        ("tasks/resubscribe", A2A_V03, lambda c, t: {"id": t}),
    ],
)
async def test_a_failing_store_answers_internal_error_without_its_text(
    server: JsonRpcServer, caplog: pytest.LogCaptureFixture, method: str, version: str, params: Any
) -> None:
    context_id, task_id = await _started_task(server)
    server.store.get = _failing_get
    caplog.set_level(logging.ERROR)

    response = await server.rpc(method, params(context_id, task_id), headers=_ALICE, version=version)

    _assert_bare_internal_error(response)
    assert len(_logged_causes(caplog)) == 1


@pytest.mark.parametrize(
    ("method", "version", "params"),
    [
        ("SendStreamingMessage", "1.0", lambda c, t: {"message": _message(c, t)}),
        ("SubscribeToTask", "1.0", lambda c, t: {"id": t}),
        ("message/stream", A2A_V03, lambda c, t: {"message": _message_v03(c, t)}),
        ("tasks/resubscribe", A2A_V03, lambda c, t: {"id": t}),
    ],
)
async def test_a_stream_that_fails_after_its_first_event_ends_with_internal_error(
    server: JsonRpcServer, caplog: pytest.LogCaptureFixture, method: str, version: str, params: Any
) -> None:
    context_id, task_id = await _started_task(server)

    async def first_event_then_failure(*args: Any, **kwargs: Any) -> AsyncIterator[Task]:
        yield Task(
            id=task_id, context_id=context_id, status=TaskStatus(state=TaskState.TASK_STATE_WORKING)
        )
        raise _database_down()

    server.handler.on_message_send_stream = first_event_then_failure
    server.handler.on_subscribe_to_task = first_event_then_failure
    server.handler.verify_declared_extensions = lambda *args, **kwargs: None
    caplog.set_level(logging.ERROR)

    events = await server.rpc(method, params(context_id, task_id), headers=_ALICE, version=version)

    assert isinstance(events, list) and len(events) == 2, events
    assert "result" in events[0], events
    _assert_bare_internal_error(events)
    assert len(_logged_causes(caplog)) == 1


async def test_an_a2a_error_keeps_its_text(server: JsonRpcServer) -> None:
    response = await server.rpc("GetTask", {"id": str(uuid.uuid4())}, headers=_ALICE)

    assert response["error"]["code"] == TASK_NOT_FOUND
    assert response["error"]["message"] != "Internal error"


@pytest.mark.parametrize("version", ["1.0", A2A_V03])
async def test_an_internal_error_raised_with_a_message_keeps_it(server: JsonRpcServer, version: str) -> None:
    _, task_id = await _started_task(server)

    async def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise InternalError(message=f"Final state for task {task_id} is unavailable.")

    server.handler.on_get_task = unavailable
    method = "GetTask" if version == "1.0" else "tasks/get"

    response = await server.rpc(method, {"id": task_id}, headers=_ALICE, version=version)

    assert response["error"]["code"] == INTERNAL_ERROR
    assert response["error"]["message"] == f"Final state for task {task_id} is unavailable."
