"""Where an ADK run pauses for the user, and how the user's reply resumes it.

ADK pauses a run on a long-running tool call: a call whose id is in the
event's ``long_running_tool_ids`` and which no function response has
answered yet. A ``LongRunningFunctionTool`` whose function returns None,
the built-in ``request_input`` tool, ``tool_context.request_confirmation``
(``adk_request_confirmation``) and ``tool_context.request_credential``
(``adk_request_credential``) all end that way, and so does a workflow node
that yields ``RequestInput`` or asks for confirmation
(``adk_request_input``). The agent returns, and the
call waits in the session until a function response with its id arrives.
A long-running function that returns a value answers its own call, so the
run goes on without a pause, as in ADK itself.

On the A2A side the pause looks the way a LangGraph ``interrupt()`` does:
``INPUT_REQUIRED`` with a text part asking the question, a data part with
the call (``{"name": ..., "args": ...}``), and the call's id as
``interruptId``. The user answers with an ordinary message, read by the rule
every adapter follows (``aion.core.a2a.reply_of``), and the server turns it
into the function response ADK waits for: a data part that holds an object is
the response as it is, and any other value - other data, the ``actionId`` of
a pressed card button, the text - is ``{"result": ...}``. Text stays text:
JSON written in it is not parsed.

A confirmation (``adk_request_confirmation``) is ADK's ``ToolConfirmation``,
and the server judges no answer on the agent's behalf: a data part that is
that object is the response as it is, and a string - a text, a pressed
button's ``actionId``, a data part that holds a string - reaches the agent
unconfirmed, as the confirmation's ``payload`` (``{"text": ...}``,
``{"data": ...}``). A tool that asked with
``tool_context.request_confirmation`` reads it there and decides; a tool ADK
confirms for itself (``require_confirmation=True``) is confirmed by the
object, or by the agent's ``before_tool_callback``, which runs before ADK
checks the confirmation and may set it from the payload.

The question states what its answer may be as a JSON Schema
(``PendingCall.response_schema``), which a client reads under
``responseSchema`` and the server checks the reply against before the run
resumes: ``request_input``'s own ``response_schema``, and for a confirmation
either ``ToolConfirmation`` or a string. Any other call states none.

Several calls can wait at once - the branches of a workflow, or of a
``ParallelAgent``, each asking - and they are asked one at a time, the
newest first (``waiting_calls``). A reply answers the call it names under
``interruptId``, and the one asked when it names none (``answered_call``);
the executor checks it against that call's schema before the run resumes,
since the server checks a reply against the asked question's alone.

The files the reply carries follow the function response in the same
content, so the agent's model reads them with the answer.

google-adk before 2.0 does not resume an ``LlmAgent``'s run with the reply to
a long-running call its tool made (``LONG_RUNNING_REPLIES_RESUME``): the
reply is kept in the session and the model is not called. The executor fails
such a pause instead of asking a question whose answer would be lost
(``lost_reply``), and the server warns at startup about the tools that would
pause that way (``lost_reply_tools``).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Optional

from a2a.types import Message, Role, Task
from aion.adk.server.transformers.a2a_to_adk import file_part
from aion.core.a2a import Reply, named_question_id, reply_of
import google.adk
from google.adk.agents import BaseAgent, LlmAgent
from google.adk.apps import App
from google.adk.events import Event
from google.adk.tools import BaseTool
from google.adk.tools.tool_confirmation import ToolConfirmation
from google.genai import types
from pydantic import ValidationError

__all__ = [
    "CONFIRMATION_CALL",
    "CREDENTIAL_CALL",
    "DEFAULT_QUESTION",
    "INPUT_CALL",
    "LONG_RUNNING_REPLIES_RESUME",
    "PendingCall",
    "answered_call",
    "asked_call_id",
    "lost_reply",
    "lost_reply_tools",
    "paused_on",
    "reply_content",
    "task_waiting_calls",
    "waiting_call",
    "waiting_calls",
]

# The names ADK gives the calls its own pausing tools make.
INPUT_CALL = "adk_request_input"
CONFIRMATION_CALL = "adk_request_confirmation"
CREDENTIAL_CALL = "adk_request_credential"

DEFAULT_QUESTION = "Agent requires input"
"""What the user is asked when the call names no question: the text a
LangGraph ``interrupt()`` without a prompt asks with."""


def _resumes_long_running_replies() -> bool:
    major = str(getattr(google.adk, "__version__", "")).split(".", 1)[0]
    return not major.isdigit() or int(major) >= 2


LONG_RUNNING_REPLIES_RESUME: bool = _resumes_long_running_replies()
"""Whether the installed ADK resumes an ``LlmAgent``'s run with the reply to its long-running call.

google-adk 2.0 and later do. Before 2.0, a resumed ``LlmAgent`` pauses again
when one of the run's last two events makes a long-running call, without
checking that a response answers it, so the reply is kept in the session and
the model is not called. A confirmation (``adk_request_confirmation``)
resumes on every release."""


@dataclass(frozen=True)
class PendingCall:
    """A long-running tool call the run paused on.

    call_id       — the call's id, which the function response must carry.
    name          — the called function's name.
    args          — the call's arguments.
    author        — the agent that made the call, which a reply resumes.
    invocation_id — the invocation the call belongs to.
    """

    call_id: str
    name: str
    args: dict[str, Any]
    author: str
    invocation_id: str

    @property
    def question(self) -> str:
        """What the user is asked: the request's message, the confirmation's hint, or a generic question."""
        if self.name == INPUT_CALL:
            message = self.args.get("message")
            if isinstance(message, str) and message:
                return message
        elif self.name == CONFIRMATION_CALL:
            confirmation = self.args.get("toolConfirmation") or {}
            hint = confirmation.get("hint") if isinstance(confirmation, dict) else None
            if isinstance(hint, str) and hint:
                return hint
        return DEFAULT_QUESTION

    @property
    def response_schema(self) -> Optional[dict[str, Any]]:
        """The JSON Schema of the answer, or None when the call states none.

        ``request_input`` states its own, ``response_schema``. A
        confirmation takes ADK's ``ToolConfirmation``, which confirms, or a
        string, which reaches the agent unconfirmed as the confirmation's
        payload. Any other long-running call states none.
        """
        if self.name == INPUT_CALL:
            schema = self.args.get("response_schema")
            return schema if isinstance(schema, (dict, bool)) else None
        if self.name == CONFIRMATION_CALL:
            return {"anyOf": [ToolConfirmation.model_json_schema(), {"type": "string"}]}
        return None


def _long_running_calls(event: Event) -> list[PendingCall]:
    if event.partial or not event.long_running_tool_ids:
        return []
    return [
        PendingCall(
            call_id=call.id,
            name=call.name or "",
            args=dict(call.args or {}),
            author=event.author or "",
            invocation_id=event.invocation_id or "",
        )
        for call in event.get_function_calls()
        if call.id in event.long_running_tool_ids
    ]


def paused_on(last_events: Sequence[Event]) -> Optional[PendingCall]:
    """The call a finished run paused on, or None when it ran to its end.

    ADK pauses right after the event that makes a long-running call, or
    after the response the tool gave to it at once, so the call is in one of
    the run's last two events - the same window ADK's ``LlmAgent`` checks
    before it stops.

    Args:
        last_events: The run's last non-partial events, oldest first.
    """
    for event in reversed(last_events[-2:]):
        calls = _long_running_calls(event)
        if calls:
            return calls[-1]
    return None


def _root_agent(agent: Any) -> Optional[BaseAgent]:
    root = agent.root_agent if isinstance(agent, App) else agent
    return root if isinstance(root, BaseAgent) else None


def lost_reply(call: PendingCall, agent: Any) -> bool:
    """Whether the installed ADK would not resume the run with the reply to ``call``.

    True before google-adk 2.0 (``LONG_RUNNING_REPLIES_RESUME``) for a
    long-running call an ``LlmAgent`` made with a tool - a
    ``LongRunningFunctionTool`` whose function returned None, or any tool
    ADK runs as long-running. A confirmation resumes on every release, a
    credential request fails the task anyway, and a custom agent's own
    long-running call is left to the agent: the check that loses the reply
    is in the ``LlmAgent``'s flow.

    Args:
        call: The call the run paused on.
        agent: The server's root agent, or the ADK ``App`` that holds it.
    """
    if LONG_RUNNING_REPLIES_RESUME or call.name in (CONFIRMATION_CALL, CREDENTIAL_CALL):
        return False
    root = _root_agent(agent)
    return root is not None and isinstance(root.find_agent(call.author), LlmAgent)


def lost_reply_tools(agent: Any) -> list[tuple[str, str]]:
    """The long-running tools of the agent's tree whose replies the installed ADK would lose.

    Empty from google-adk 2.0 on (``LONG_RUNNING_REPLIES_RESUME``). Each
    entry is ``(agent name, tool name)``, in tree order, for a tool an
    ``LlmAgent`` lists itself that ADK runs as long-running, such as a
    ``LongRunningFunctionTool``. A toolset's tools are known only once a
    request lists them, and are not included.

    Args:
        agent: The server's root agent, or the ADK ``App`` that holds it.
    """
    if LONG_RUNNING_REPLIES_RESUME:
        return []
    found: list[tuple[str, str]] = []

    def visit(node: BaseAgent) -> None:
        if isinstance(node, LlmAgent):
            for tool in node.tools:
                if isinstance(tool, BaseTool) and tool.is_long_running:
                    found.append((node.name, tool.name))
        for sub_agent in node.sub_agents:
            visit(sub_agent)

    root = _root_agent(agent)
    if root is not None:
        visit(root)
    return found


def waiting_calls(events: Iterable[Event], *, invocation_id: Optional[str] = None) -> list[PendingCall]:
    """The long-running calls a session still waits on, oldest first.

    A call is answered once a function response with its id is in the
    session after it. Several calls can wait at once - the branches of a
    workflow, or of a ``ParallelAgent``, each asking - and they are asked
    one at a time: the newest one still waiting first, and the one before
    it once that is answered.

    Args:
        events: The session's events, oldest first.
        invocation_id: Only the calls of this invocation; every call when None.
    """
    pending: dict[str, PendingCall] = {}
    for event in events:
        for response in event.get_function_responses():
            pending.pop(response.id, None)
        for call in _long_running_calls(event):
            if invocation_id is None or call.invocation_id == invocation_id:
                pending[call.call_id] = call
    return list(pending.values())


def waiting_call(events: Iterable[Event], *, invocation_id: Optional[str] = None) -> Optional[PendingCall]:
    """The long-running call a session waits on that is asked next - the newest of ``waiting_calls`` - or None."""
    pending = waiting_calls(events, invocation_id=invocation_id)
    return pending[-1] if pending else None


def asked_call_id(task: Optional[Task]) -> Optional[str]:
    """The id of the call a waiting task's question asks - its ``interruptId`` - or None when it names none.

    The question is the task's status message while the task waits. Once the
    reply has reached the task the server keeps the question in its history
    instead, where it is the agent's last message.

    Args:
        task: The task the reply continues, or None for a new one.
    """
    if task is None:
        return None
    if task.status.HasField("message"):
        return named_question_id(task.status.message)
    question = next((message for message in reversed(task.history) if message.role == Role.ROLE_AGENT), None)
    return named_question_id(question)


def task_waiting_calls(events: Iterable[Event], asked_id: Optional[str]) -> list[PendingCall]:
    """The calls a task that waits for input waits on, oldest first.

    A task waits on the run it paused: the call its question asks, which the
    question names under ``interruptId``, and every other call of the same
    invocation still waiting - the branches of a workflow, or of a
    ``ParallelAgent``, that asked at once. The calls of other invocations
    belong to other tasks of the session, a cancelled one's among them, and
    a reply to this task never answers them. A task whose question names no
    waiting call - one an outbox Task left waiting - waits on none.

    Args:
        events: The session's events, oldest first.
        asked_id: The ``interruptId`` of the task's question
            (``asked_call_id``), or None when it has none.
    """
    if asked_id is None:
        return []
    pending = waiting_calls(events)
    asked = next((call for call in pending if call.call_id == asked_id), None)
    if asked is None:
        return []
    return [call for call in pending if call.invocation_id == asked.invocation_id]


def answered_call(waiting: Sequence[PendingCall], message: Optional[Message]) -> Optional[PendingCall]:
    """The waiting call ``message`` answers, or None when it names a call that does not wait.

    A reply names the call it answers by the call's id under ``interruptId``,
    the id its question carries; one that names none answers the call asked,
    the newest one waiting.

    Args:
        waiting: The calls the session waits on, oldest first (``waiting_calls``).
        message: The user's A2A message.
    """
    named = named_question_id(message)
    if named is None:
        return waiting[-1] if waiting else None
    return next((call for call in waiting if call.call_id == named), None)


def _response(call: PendingCall, reply: Reply) -> dict[str, Any]:
    if call.name == CONFIRMATION_CALL:
        return _confirmation(reply)
    if reply.has_data and isinstance(reply.data, dict):
        return reply.data
    return {"result": reply.value}


def _confirmation(reply: Reply) -> dict[str, Any]:
    """The confirmation a reply gives: ADK's object as it is, else the reply itself, unconfirmed."""
    if reply.has_data and _is_tool_confirmation(reply.data):
        return reply.data
    answer: dict[str, Any] = {}
    text = reply.text or reply.action_id
    if text:
        answer["text"] = text
    if reply.has_data:
        answer["data"] = reply.data
    return {"payload": answer}


def _is_tool_confirmation(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    try:
        ToolConfirmation.model_validate(value)
    except ValidationError:
        return False
    return True


def reply_content(call: PendingCall, message: Optional[Message]) -> types.Content:
    """The user's reply to ``call``, as the function response ADK resumes with.

    The reply's files come after the function response, in the order the
    message has them, as files of an ordinary message do
    (``ADKTransformer.transform_context``).

    Args:
        call: The call the session waits on.
        message: The user's A2A message.
    """
    reply = reply_of(message)
    answer = types.Part(
        function_response=types.FunctionResponse(
            id=call.call_id,
            name=call.name,
            response=_response(call, reply),
        )
    )
    return types.Content(role="user", parts=[answer, *(file_part(part) for part in reply.files)])
