"""One turn at a time in a conversation, across the servers of one agent.

The turn that answers holds its context in ``context_reservations``, which
every server reads. So while one server runs a turn, a message into the same
context that would start another task's turn is refused on the other server
too: ``context_busy``, naming the caller's running task, and no task is
created. A cancel sent to the other server ends the task, and the
conversation is free at once: the message sent right after the cancel is
answered.
"""

from __future__ import annotations

import uuid

import pytest
from a2a.types import TaskState

from tests.scenarios.commands import echo_text
from tests.scenarios.harness import ScenarioClient, final_task, reply_texts, run_until_working

pytestmark = [pytest.mark.distributed]

SLOW_SECONDS = 6
"""Long enough that the other server's message and the cancel land mid-turn."""

INVALID_PARAMS = -32602


def _refusal(response: dict) -> dict:
    """The ``ErrorInfo`` metadata of an ``InvalidParams`` refusal."""
    error = response.get("error")
    assert error is not None, f"the request was served: {response}"
    assert error["code"] == INVALID_PARAMS, error
    return error["data"][0]["metadata"]


@pytest.mark.command("slow")
async def test_a_turn_on_one_server_holds_its_conversation_on_the_other(
    clients: tuple[ScenarioClient, ScenarioClient],
) -> None:
    """``context_busy`` naming the running task, and no task; after a cancel the next message is answered."""
    first, second = clients
    task_id, _ = await run_until_working(first, f"slow {SLOW_SECONDS}")
    context_id = (await first.get_task(task_id)).context_id

    busy = await second.rpc(
        "SendMessage",
        {
            "message": {
                "messageId": uuid.uuid4().hex,
                "contextId": context_id,
                "role": "ROLE_USER",
                "parts": [{"text": "echo next"}],
            }
        },
    )

    assert _refusal(busy) == {"code": "context_busy", "retryable": "true", "taskId": task_id}
    assert [task.id for task in await second.tasks_in_context(context_id)] == [task_id]

    assert (await second.cancel(task_id)).status.state == TaskState.TASK_STATE_CANCELED
    events = await second.send("echo next", context_id=context_id)

    answered = final_task(events)
    assert answered.state == "COMPLETED", events
    assert answered.task_id != task_id
    assert reply_texts(events) == [echo_text("next")]
