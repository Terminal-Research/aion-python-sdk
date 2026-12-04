"""A message that starts a task: what the server takes, and what it refuses before the task exists.

A2A allows an empty text part, and clients send one beside a file whose
caption field the user left empty. The task starts and the agent answers: the
adapters read no text from the part. A message with nothing in it - only
empty text - and a message that is not the user's are refused with
``invalid_payload``, and the conversation keeps no task for them.
"""

from __future__ import annotations

import uuid

import pytest

from tests.scenarios.harness import FileAttachment, ScenarioClient, final_task, reply_texts

pytestmark = [pytest.mark.errors]

INVALID_PARAMS = -32602

INVOICE = FileAttachment(name="invoice.txt", media_type="text/plain", content=b"Invoice 42: 100 EUR")


def _refusal(response: dict) -> dict:
    """The ``ErrorInfo`` metadata of an ``InvalidParams`` refusal."""
    error = response.get("error")
    assert error is not None, f"the request was served: {response}"
    assert error["code"] == INVALID_PARAMS, error
    return error["data"][0]["metadata"]


async def _send_raw(client: ScenarioClient, context_id: str, text: str, role: str) -> dict:
    """Send a one-part text message as JSON-RPC, past the harness client's own checks."""
    message = {"messageId": uuid.uuid4().hex, "contextId": context_id, "role": role, "parts": [{"text": text}]}
    return await client.rpc("SendMessage", {"message": message})


async def test_a_file_with_an_empty_caption_is_answered(client: ScenarioClient) -> None:
    """A file sent with an empty caption starts a task, and the agent answers it."""
    events = await client.send("", files=[INVOICE])

    answered = final_task(events)
    assert answered.state == "COMPLETED", events
    assert reply_texts(events)


@pytest.mark.parametrize(
    ("text", "role"),
    [("", "ROLE_USER"), ("echo hi", "ROLE_AGENT")],
    ids=["only-empty-text", "from-the-agent"],
)
async def test_a_message_that_cannot_start_a_task_is_refused_and_leaves_no_task(
    client: ScenarioClient, text: str, role: str,
) -> None:
    """Only empty text, or a message from the agent, is refused with invalid_payload, and no task is kept."""
    context_id = str(uuid.uuid4())

    refused = await _send_raw(client, context_id, text, role)

    assert _refusal(refused) == {"code": "invalid_payload", "retryable": "false"}
    assert await client.tasks_in_context(context_id) == []
