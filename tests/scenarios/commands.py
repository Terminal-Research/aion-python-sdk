"""The command contract every scenario agent implements.

One registry, shared by the agents and by the tests. The agents read it to
know what to answer; the tests read it to know what to expect. A behaviour
that differs between frameworks belongs in ``frameworks.UNSUPPORTED``, never
in a branch here.

Wire format: the first word of the inbound text is the command key, the rest
is its argument. An unknown key answers with the menu, the same text ``help``
answers with.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from collections.abc import Sequence
from typing import Any, Optional

from pydantic import BaseModel

__all__ = [
    "Command",
    "COMMANDS",
    "COMMANDS_BY_KEY",
    "ParsedCommand",
    "parse_command",
    "help_text",
    "echo_text",
    "slow_text",
    "DEFAULT_SLOW_SECONDS",
    "stream_chunks",
    "stream_text",
    "STREAM_SLOW_INTERVAL_SECONDS",
    "thought_text",
    "thoughts_texts",
    "think_text",
    "REACTION_KEY",
    "react_text",
    "step_text",
    "steps_texts",
    "ids_text",
    "BIG_KILOBYTES",
    "big_text",
    "ask_question",
    "ask_answer_text",
    "ask_twice_questions",
    "ask_twice_answer_text",
    "ask_value_question",
    "ask_value_text",
    "ASK_SCHEMA",
    "ASK_SCHEMA_QUESTION",
    "NOT_IMPLEMENTED_PREFIX",
    "not_implemented_text",
    "IdsResponse",
    "HistoryResponse",
    "ExtResponse",
    "WhoamiResponse",
    "EventResponse",
    "ConfigResponse",
    "PartsResponse",
    "parts_text",
    "ARTIFACT_DATA_NAME",
    "ARTIFACT_FILE_NAME",
    "ARTIFACT_URL_NAME",
    "ARTIFACT_FILE_BYTES",
    "ARTIFACT_FILE_MEDIA_TYPE",
    "ARTIFACT_URL",
    "artifacts_data_parts",
    "artifacts_text",
    "SEND_FILE_ROUTES",
    "SEND_FILE_NAME",
    "SEND_FILE_BYTES",
    "SEND_FILE_MEDIA_TYPE",
    "SEND_FILE_TEXT",
    "CARD_TITLE",
    "card_jsx",
    "card_text",
    "OUTBOX_MESSAGE_TEXT",
    "OUTBOX_TASK_HISTORY_TEXT",
    "OUTBOX_TASK_ARTIFACT_NAME",
    "OUTBOX_TASK_ARTIFACT_TEXT",
    "OUTBOX_TASK_METADATA",
    "OUTBOX_FAILED_REASON",
    "OUTBOX_PAUSE_QUESTION",
    "OUTBOX_PREFACE_TEXT",
    "FAIL_MODES",
    "FAIL_REPLY_TEXT",
    "FAIL_MESSAGE",
    "FAIL_REASON_TEXT",
]


# --------------------------------------------------------------------------
# Structured answers
#
# A command whose answer is compared field by field replies with the JSON of
# one of these models in a single message. The model is the contract: the
# agent builds it, the test parses with it.
# --------------------------------------------------------------------------

class IdsResponse(BaseModel):
    """Task and context identity as the agent sees it."""

    task_id: Optional[str] = None
    context_id: Optional[str] = None


class HistoryResponse(BaseModel):
    """What the conversation already holds, as the agent reads it in a turn.

    Attributes:
        messages: Every message, oldest first, as ``[role, text]``.
        user_texts: The text of the user's messages only.
        newest_agent_text: The text of the agent's newest message.
        task_ids: Every task, oldest first.
        completed_task_ids: The tasks that completed.
        newest_task_ids: The two newest tasks.
        answers: The text each task answered with, by task id.
        artifact_names: The names of the artifacts the tasks produced.
        data: The first value of the artifact named ``data``.
        file_text: The content of the artifact named ``file``, read as text.
    """

    messages: list[list[str]] = []
    user_texts: list[str] = []
    newest_agent_text: Optional[str] = None
    task_ids: list[str] = []
    completed_task_ids: list[str] = []
    newest_task_ids: list[str] = []
    answers: dict[str, Optional[str]] = {}
    artifact_names: list[str] = []
    data: Optional[Any] = None
    file_text: Optional[str] = None


class ExtResponse(BaseModel):
    """What the request's extension activation looks like inside the agent."""

    active: list[str] = []
    unknown: list[str] = []
    event_kind: Optional[str] = None
    event_id: Optional[str] = None
    has_distribution: bool = False


class WhoamiResponse(BaseModel):
    """Identity carried by the daemon extension payload."""

    daemon_identity_id: Optional[str] = None
    requester_identity_id: Optional[str] = None
    environment: Optional[str] = None
    behavior: Optional[str] = None


class EventResponse(BaseModel):
    """What the event carried, and which router handler it reached.

    ``handler`` is the name of the handler the SDK's event router picked, and
    is absent on a framework whose adapter has no router: the delivery of the
    event is the contract both frameworks share, the routing is one
    framework's.
    """

    kind: Optional[str] = None
    event_id: Optional[str] = None
    payload: dict = {}
    handler: Optional[str] = None


class ConfigResponse(BaseModel):
    """One configuration key as resolved by the running agent."""

    key: str
    present: bool
    value: Optional[str] = None


class PartsResponse(BaseModel):
    """The inbound message as the agent saw it: one entry per part, in order.

    ``kinds`` names the content each part carried - ``text``, ``raw``, ``url``
    or ``data`` - which is how a scenario tells whether the server converted
    an inline file before the agent ran. ``data`` and ``data_metadata`` are
    each data part's content and metadata, in order, as the inbox holds them.
    """

    kinds: list[str] = []
    urls: list[str] = []
    raw_bytes: int = 0
    data: list[Any] = []
    data_metadata: list[dict[str, Any]] = []


# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Command:
    """One command in the contract.

    Attributes:
        key: First word of the inbound text.
        summary: One line, as it appears in the menu.
        argument_hint: Placeholder shown in the menu; empty when the command
            takes no argument.
        tags: pytest markers the scenarios for this command carry.
        response_model: Model the answer parses into, when the answer is
            structured JSON rather than prose.
    """

    key: str
    summary: str
    argument_hint: str = ""
    tags: tuple[str, ...] = ()
    response_model: Optional[type[BaseModel]] = field(default=None)

    @property
    def usage(self) -> str:
        """The command as written in the menu, argument placeholder included."""
        return f"{self.key} {self.argument_hint}".strip()


COMMANDS: tuple[Command, ...] = (
    Command("help", "Show this menu", tags=("smoke",)),
    Command("echo", "Reply with the argument, unchanged", "<text>", ("smoke", "events")),
    Command("stream", "Stream an answer in n chunks", "<n>", ("streaming",)),
    Command("stream-marked", "Stream an answer in n chunks, marking the last one", "<n>", ("streaming",)),
    Command("stream-slow", "Stream an answer in n chunks, a quarter of a second apart", "<n>", ("streaming",)),
    Command("think", "Think n thoughts, then reply", "<n>", ("streaming",)),
    Command("react", "React to the inbound message, then reply", tags=("events",)),
    Command("steps", "Emit n working statuses, then complete", "<n>", ("events",)),
    Command("slow", "Reply after n seconds", "<sec>", ("lifecycle",)),
    Command("artifacts", "Emit a two-part data artifact, an inline file and a url",
            tags=("artifacts", "files")),
    Command("send-file", "Send one inline file: artifact | reply | outbox-message | outbox-task",
            "<route>", ("files",)),
    Command("card", "Emit one card", tags=("artifacts",)),
    Command("outbox-task", "Return an A2A Task through the outbox", tags=("events",)),
    Command("outbox-message", "Return an A2A Message through the outbox", tags=("events",)),
    Command("outbox-history", "Return an A2A Task through the outbox that only adds a message",
            tags=("events",)),
    Command("outbox-failed", "Fail the task through an A2A Task in the outbox, with a reason",
            tags=("events", "terminal_states")),
    Command("outbox-pause", "Leave the task waiting for input through an A2A Task in the outbox",
            tags=("events", "interrupts")),
    Command("outbox-after-reply", "Reply through the thread, then return an A2A Message through the outbox",
            tags=("events",)),
    Command("outbox-failed-after-reply", "Reply through the thread, then fail through an A2A Task in the outbox",
            tags=("events", "terminal_states")),
    Command("ask", "Ask a question, then quote the answer", tags=("interrupts",)),
    Command("ask-twice", "Ask two questions in a row", tags=("interrupts",)),
    Command("ask-fail", "Ask a question, then fail on the answer", tags=("interrupts", "errors")),
    Command("ask-value", "Ask a question with options, then report what the answer gave as JSON", tags=("interrupts",)),
    Command("ask-schema", "Ask a question whose answer must match a JSON Schema, then report it as JSON",
            tags=("interrupts",)),
    Command("fail", "Fail on purpose: exception | after-reply | reason | mid-stream", "<mode>",
            ("errors", "terminal_states")),
    Command("ext", "Report active and unknown extensions", tags=("extensions",),
            response_model=ExtResponse),
    Command("whoami", "Report the daemon identity", tags=("daemon",), response_model=WhoamiResponse),
    Command("event", "Report the event this turn carried", tags=("extensions", "events"),
            response_model=EventResponse),
    Command("config", "Report one configuration value", "<key>", ("config",),
            response_model=ConfigResponse),
    Command("ids", "Report task and context ids", tags=("events", "lifecycle"),
            response_model=IdsResponse),
    Command("history", "Report what the conversation already holds", tags=("events",),
            response_model=HistoryResponse),
    Command("big", "Reply with n KB of text", "<kb>", ("errors",)),
    Command("parts", "Report the kinds of parts the inbound message carried", tags=("files",),
            response_model=PartsResponse),
)

COMMANDS_BY_KEY: dict[str, Command] = {command.key: command for command in COMMANDS}


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class ParsedCommand:
    """An inbound text split into its command key and argument."""

    key: str
    argument: str
    known: bool

    def int_argument(self, default: int) -> int:
        """The argument as an int, or ``default`` when it is absent or not a number."""
        try:
            return int(self.argument.strip())
        except (TypeError, ValueError):
            return default

    def float_argument(self, default: float) -> float:
        """The argument as a float, or ``default`` when it is absent or not a number."""
        try:
            return float(self.argument.strip())
        except (TypeError, ValueError):
            return default


def parse_command(text: Optional[str]) -> ParsedCommand:
    """Split inbound text into a command key and its argument."""
    key, _, argument = (text or "").strip().partition(" ")
    key = key.strip()
    return ParsedCommand(key=key, argument=argument.strip(), known=key in COMMANDS_BY_KEY)


# --------------------------------------------------------------------------
# Expected answers
#
# Every deterministic string an agent sends is built here, so the agent and
# the assertion cannot drift apart.
# --------------------------------------------------------------------------

MENU_HEADER = "Scenario commands:"


def help_text() -> str:
    """The menu, answered by ``help`` and by any unknown command."""
    width = max(len(command.usage) for command in COMMANDS)
    lines = [MENU_HEADER]
    lines.extend(f"  {command.usage.ljust(width)}  {command.summary}" for command in COMMANDS)
    return "\n".join(lines)


def echo_text(argument: str) -> str:
    """What ``echo <text>`` answers: the argument and nothing else."""
    return argument


DEFAULT_SLOW_SECONDS = 10


def slow_text(seconds: float) -> str:
    """What ``slow <sec>`` answers after sleeping."""
    return f"slept {seconds}s"


def stream_chunks(count: int) -> tuple[str, ...]:
    """The chunks ``stream <n>`` streams, in order."""
    return tuple(f"[chunk {index}/{count}]" for index in range(1, count + 1))


def stream_text(count: int) -> str:
    """The whole answer ``stream <n>`` adds up to."""
    return "".join(stream_chunks(count))


STREAM_SLOW_INTERVAL_SECONDS = 0.25
"""The pause before each chunk of ``stream-slow <n>``, which streams the chunks of ``stream <n>``.

Long enough that a scenario can act while one section is still being
streamed: read the task, or subscribe to it on another server.
"""


# What ``think <n>`` sends, in order: n thoughts, then a reply. The reply is a
# text no thought has, so a scenario reading the stream or the stored task can
# tell the thoughts from what the agent said.
def thought_text(index: int, count: int) -> str:
    """The text of one thought ``think <n>`` sends."""
    return f"thought {index}/{count}"


def thoughts_texts(count: int) -> tuple[str, ...]:
    """Every thought ``think <n>`` sends, in order."""
    return tuple(thought_text(index, count) for index in range(1, count + 1))


def think_text() -> str:
    """The reply ``think <n>`` sends after its thoughts."""
    return "done thinking"


# What ``react`` does with the message event it arrives on: one reaction to
# that message, then a reply. Without an event there is no message to react
# to, and only the reply goes out.
REACTION_KEY = "thumbsup"


def react_text() -> str:
    """The reply ``react`` sends after its reaction."""
    return "reacted"


def step_text(index: int, count: int) -> str:
    """The text of one working status emitted by ``steps <n>``."""
    return f"step {index}/{count}"


def steps_texts(count: int) -> tuple[str, ...]:
    """Every working status ``steps <n>`` emits, in order."""
    return tuple(step_text(index, count) for index in range(1, count + 1))


def ids_text(task_id: Optional[str], context_id: Optional[str]) -> str:
    """The JSON ``ids`` answers with."""
    return IdsResponse(task_id=task_id, context_id=context_id).model_dump_json()


def parts_text(
    kinds: list[str],
    urls: list[str],
    raw_bytes: int,
    data: list[Any] = (),
    data_metadata: list[dict[str, Any]] = (),
) -> str:
    """The JSON ``parts`` answers with."""
    return PartsResponse(
        kinds=kinds,
        urls=urls,
        raw_bytes=raw_bytes,
        data=list(data),
        data_metadata=list(data_metadata),
    ).model_dump_json()


# What ``artifacts`` emits, in order: a data artifact of two parts, an inline
# file, and a url. The file is the one the server may convert; the other two
# are there to show it converts nothing else.
ARTIFACT_DATA_NAME = "data"
ARTIFACT_FILE_NAME = "file"
ARTIFACT_URL_NAME = "url"
ARTIFACT_FILE_BYTES = b"scenario file content\n"
ARTIFACT_FILE_MEDIA_TYPE = "text/plain"
ARTIFACT_URL = "https://example.invalid/scenario-file.txt"


def artifacts_data_parts() -> tuple[dict, dict]:
    """The two structured parts of the data artifact ``artifacts`` emits."""
    return ({"index": 1, "label": "first"}, {"index": 2, "label": "second"})


def artifacts_text() -> str:
    """What ``artifacts`` says once every artifact is out."""
    return "3 artifacts sent"


# What ``send-file`` sends, and every route an agent can hand the server a file
# by: an artifact posted to the thread, a reply that carries the file beside
# its text, and the message or task returned through the outbox. With a
# storage backend each route has to deliver a URL; without one, the bytes.
SEND_FILE_ROUTES = ("artifact", "reply", "outbox-message", "outbox-task")
SEND_FILE_NAME = "sent-file.txt"
SEND_FILE_BYTES = b"file sent by the agent\n"
SEND_FILE_MEDIA_TYPE = "text/plain"
SEND_FILE_TEXT = "file attached"


# The card ``card`` emits. Written out here rather than built from the SDK's
# component classes: the agent passes this document to ``Card(jsx=...)``
# unchanged, so the string below is both what the agent sends and what the
# client must receive, and nothing can render it into something else on the
# way.
CARD_TITLE = "Scenario card"
CARD_BODY = "A card the scenarios can recognize."
CARD_FIELD_LABEL = "Env"
CARD_FIELD_VALUE = "scenario"
CARD_BUTTON_LABEL = "Approve"
CARD_BUTTON_ID = "approve"


def card_jsx() -> str:
    """The card document ``card`` emits, exactly as it goes on the wire."""
    return (
        f'<Card title="{CARD_TITLE}">\n'
        f"<Text>{CARD_BODY}</Text>\n"
        "<Fields>\n"
        f'<Field label="{CARD_FIELD_LABEL}">{CARD_FIELD_VALUE}</Field>\n'
        "</Fields>\n"
        "<Divider />\n"
        "<Actions>\n"
        f'<Button id="{CARD_BUTTON_ID}" style="primary">{CARD_BUTTON_LABEL}</Button>\n'
        "</Actions>\n"
        "</Card>"
    )


def card_text() -> str:
    """What ``card`` says once the card is out."""
    return "card sent"


BIG_KILOBYTES = 64
"""The size the scenarios ask ``big`` for.

A payload large enough that a truncation or a re-encoding on the way out
would show, and small enough to stay an ordinary scenario. It is not a claim
about a maximum: the SDK declares no limit on a reply's size, and this number
does not introduce one.
"""

BIG_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"


def big_text(kilobytes: int) -> str:
    """The filler ``big <kb>`` answers with: exactly ``kb`` * 1024 characters."""
    size = max(0, kilobytes) * 1024
    repeats = size // len(BIG_ALPHABET) + 1
    return (BIG_ALPHABET * repeats)[:size]


ASK_QUESTION = "What should I use?"


def ask_question() -> str:
    """The question ``ask`` interrupts with."""
    return ASK_QUESTION


def ask_answer_text(answer: str) -> str:
    """What ``ask`` answers once the user has replied."""
    return f"you said: {answer}"


def ask_twice_questions() -> tuple[str, str]:
    """The two questions ``ask-twice`` interrupts with, in order."""
    return ("First of two: what should I use?", "Second of two: are you sure?")


ASK_VALUE_QUESTION = "Which language?"
ASK_VALUE_OPTIONS = ("Python", "Go")


def ask_value_question() -> dict[str, Any]:
    """What ``ask-value`` asks: a question with options, the shape a client shows as a choice."""
    return {"prompt": ASK_VALUE_QUESTION, "options": list(ASK_VALUE_OPTIONS)}


ASK_SCHEMA_QUESTION = "Which language? Answer with an object."
"""What ``ask-schema`` asks."""

ASK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"language": {"type": "string", "enum": list(ASK_VALUE_OPTIONS)}},
    "required": ["language"],
}
"""The JSON Schema ``ask-schema`` states for its answer; it answers with ``ask_value_text``."""


def ask_value_text(value: Any, files: Sequence[str] = ()) -> str:
    """What ``ask-value`` answers: the value the framework handed the agent, as JSON.

    ``files`` are the names of the files of the reply's message, which the
    agent reads from its thread as on any turn; the answer names them after
    the value when there are any.
    """
    text = f"you sent: {json.dumps(value, sort_keys=True)}"
    return f"{text}; files: {', '.join(files)}" if files else text


def ask_twice_answer_text(first: str, second: str) -> str:
    """What ``ask-twice`` answers once both questions have been answered.

    Both answers, in the order they were given: which one arrived first is
    the part a resumed interrupt can get wrong.
    """
    return f"1: {first}, 2: {second}"


# What the outbox commands put into the A2A payload they return. The point of
# these two is that the agent hands the server a finished A2A object instead
# of speaking through the thread, so every value here is one a scenario looks
# for in the task the server stored, not only in the stream.
OUTBOX_MESSAGE_TEXT = "outbox message"
OUTBOX_TASK_HISTORY_TEXT = "outbox task history"
OUTBOX_TASK_ARTIFACT_NAME = "outbox-artifact"
OUTBOX_TASK_ARTIFACT_TEXT = "outbox artifact content"
OUTBOX_TASK_METADATA = {"scenario": "outbox-task"}
# The reason `outbox-failed` states in the status of the Task it hands over,
# and the question `outbox-pause` asks in its own.
OUTBOX_FAILED_REASON = "outbox failure reason"
OUTBOX_PAUSE_QUESTION = "outbox question?"
# What `outbox-after-reply` and `outbox-failed-after-reply` say through the
# thread before the outbox: it has to stay in the history, before the outbox.
OUTBOX_PREFACE_TEXT = "said before the outbox"


# How `fail <mode>` fails: before saying anything, or with a reply already
# delivered - the two points an agent can crash at - or on purpose, raising
# `TaskFailedError` with a reason its caller is meant to read. A failure on the resume
# of a paused task is its own command, `ask-fail`, rather than a third mode:
# only LangGraph can pause, and `UNSUPPORTED` is keyed by command, so a mode
# could not be skipped on ADK without skipping every other mode with it.
#
# The third case the server handles - a producer that crashes after its own
# terminal state was already reported, which must not be overwritten with
# FAILED - is not one of these. No authoring surface lets an agent report a
# terminal state: `a2a_outbox` is read from the final state, which a crash
# never reaches. It is a unit test on the executor instead
# (tests/unit/server/agent/test_failed_task_closing.py).
FAIL_MODES = ("exception", "after-reply", "reason", "mid-stream")
FAIL_REPLY_TEXT = "about to fail"
FAIL_MESSAGE = "scenario failure"
FAIL_REASON_TEXT = "The scenario service is unavailable; try again later."


NOT_IMPLEMENTED_PREFIX = "not implemented: "


def not_implemented_text(key: str) -> str:
    """Answer of an agent that knows the command but does not implement it yet.

    A registry entry with no behaviour answers this rather than falling through
    to the menu, so ``test_contract`` reports a gap instead of a wrong menu.
    """
    return f"{NOT_IMPLEMENTED_PREFIX}{key}"
