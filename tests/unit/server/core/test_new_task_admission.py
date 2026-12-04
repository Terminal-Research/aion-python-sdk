"""A message that starts a task is the user's, and carries something.

The server checks both before the task exists: a message that fails either is
refused with ``invalid_payload`` and leaves nothing behind. An empty text part
beside anything else is no reason to refuse: A2A allows it, and the adapters
read no text from it.
"""

from __future__ import annotations

import pytest
from a2a.types import Message, Part, Role
from a2a.utils.errors import InvalidParamsError

from aion.server.core.app.handlers.request_handler import _require_new_task_message

REFUSED = {"code": "invalid_payload", "retryable": "false"}


def _message(*parts: Part, role: Role = Role.ROLE_USER) -> Message:
    return Message(message_id="m-1", role=role, parts=list(parts))


FILE = Part(raw=b"%PDF-1.7", media_type="application/pdf", filename="invoice.pdf")


@pytest.mark.parametrize(
    "message",
    [
        _message(Part(text=""), FILE),
        _message(Part(text="Check this"), Part(text="")),
        _message(FILE),
        _message(Part(text=" ")),
    ],
    ids=["empty-caption-and-file", "text-and-empty-text", "file-alone", "a-space"],
)
def test_a_message_with_content_is_admitted(message: Message) -> None:
    _require_new_task_message(message)


@pytest.mark.parametrize(
    "message",
    [_message(Part(text="")), _message(Part(text=""), Part(text="")), _message(Part())],
    ids=["one-empty-text", "two-empty-texts", "a-part-without-content"],
)
def test_a_message_that_carries_nothing_is_refused(message: Message) -> None:
    with pytest.raises(InvalidParamsError) as refused:
        _require_new_task_message(message)

    assert "carries nothing" in str(refused.value)
    assert refused.value.data == REFUSED


def test_a_message_from_the_agent_is_refused() -> None:
    with pytest.raises(InvalidParamsError) as refused:
        _require_new_task_message(_message(Part(text="Here is your invoice"), role=Role.ROLE_AGENT))

    assert "must come from the user" in str(refused.value)
    assert refused.value.data == REFUSED
