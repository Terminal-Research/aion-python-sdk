"""What the stand-in model answers, for both native agents.

The native agents are ordinary framework agents: a model, a tool, the
framework's own loop and memory. The one thing they cannot have is a real
model, so the model is this script - deterministic, offline, and the same
on both frameworks. Each framework wraps it in its own model interface
(``langchain_core``'s ``BaseChatModel``, ADK's ``BaseLlm``); everything
around the model is the framework's.

The script reads what a model reads - the conversation - and decides from the
latest user message, the way a scenario decides what to send:

    say <text>          answer with <text>, streamed a word at a time
    mask <text>         answer with <text>, streamed a word at a time; the
                        agent's own step after the model masks every digit
                        of the whole answer (``masked``), as a PII filter
                        does, and leaves the streamed chunks as they were
    weather <city>      say what it is about to do, call ``get_weather``,
                        then answer with the result: two model calls
    tool-only <city>    call ``get_weather`` without a word first, then answer
    recall              answer with every earlier user message of the context
    inputs              answer with a JSON description of the user message's
                        parts, as the model received them
    fail-after <n>      stream <n> words, then fail
    slow-say <path>     stream a long answer slowly, appending each word to
                        <path> as it goes - progress a scenario can watch
    slow-tool <path>    call ``ticker``, which appends to <path> until it is
                        stopped, then answer
    broken-tool <city>  call ``broken_tool``, which raises an exception
    confirm <action>    call ``confirm_action``, which asks the user (LangGraph
                        ``interrupt``), then answer with what they said
    confirm-card <action>
                        call ``confirm_with_card``, which shows its question on
                        a card with two buttons and asks for ADK's confirmation,
                        then answer with what the tool made of the reply
    delete-cache        call ``delete_cache``, which ADK confirms for itself
                        and the agent's ``before_tool_callback`` judges
    drop-table          call ``drop_table``, which ADK confirms for itself
                        and only ADK's own confirmation object confirms
    sign-in <service>   call ``sign_in``, which asks for credentials (ADK
                        ``request_credential``)
    ask-later <topic>   call ``ask_later``, an ADK ``LongRunningFunctionTool``
                        that returns nothing and waits for the user's answer,
                        then answer with what they said
    report <title>      call ``save_report``, which saves an ADK artifact
    artifacts           call ``artifact_names``, which answers with the names
                        ADK's artifact service lists for the conversation, as
                        JSON
    remember <note>     call ``remember``, which writes the note to ADK state,
                        or to the LangGraph store
    memories            call ``memories``, which answers with every note the
                        LangGraph store keeps for the user, in any conversation
    search-memory <q>   call ``recall_memory``, which searches what the ADK agent
                        kept in memory in the user's conversations, then answer
                        with the texts found, sorted, joined by `` | ``
    attach              answer with ``ATTACHED`` and the file ``ATTACHMENT``,
                        inline in the model's own answer
    state-files         call ``state_files``, which describes every file the
                        framework's state holds for the conversation, then
                        answer with what it returned
    snapshot            call ``snapshot``, which returns the image
                        ``SNAPSHOT`` (ADK puts it into the tool's function
                        response), then answer like ``tool-media``
    tool-media          answer with a JSON description of the media in the
                        function responses of the request, as the model
                        received them
    instruction         answer with the system instruction the model received
    think <text>        think ``THOUGHT`` first, streamed as the framework's
                        reasoning, then answer with <text>
    counted <path>      say ``WEATHER_PREAMBLE``, call ``count_call``, which
                        appends a line to <path> per call, then answer - how
                        a scenario sees that the tool ran exactly once
    fail-after-tool <n> say ``WEATHER_PREAMBLE``, call ``get_weather``, then
                        stream <n> words of the answer and fail
    refuse              answer with an error and no content, as a model whose
                        response was blocked does (ADK ``error_code``)
    cut-off <n>         stream <n> words, then end the response with an error,
                        as a model that ran out of tokens does (ADK
                        ``error_code``)

Before any of that, the model refuses a request that carries a file of
``REFUSED_MEDIA_TYPE``, wherever in the conversation: it fails with HTTP
status 400 before a word of answer, as a model service refuses a file type it
does not take (``refuse_files``). It refuses a conversation the same way
when a tool call in it has no result before the message after it, as model
services do (``refuse_unanswered_calls``).

The agents with two branches running at once (``langgraph_subgraph``,
``adk_parallel``) take their branches' names and answers from here too:
``BRANCHES`` and ``branch_answer``.

Anything else is answered with ``UNKNOWN_REPLY``. The tools behind the last
four are the framework's own - an interrupt, an artifact service, session
state - so each agent defines the ones its framework has.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from collections.abc import Iterable, Sequence
from typing import Any, Optional

from pydantic import BaseModel

__all__ = [
    "FORECAST_DEGREES",
    "MASK_COMMAND",
    "masked",
    "masks",
    "Forecast",
    "forecast_for",
    "RECALL_PREFIX",
    "NOTED",
    "REPORT_FILENAME",
    "REPORT_SAVED",
    "ATTACHED",
    "ATTACHMENT",
    "STATE_FILES_TOOL",
    "SNAPSHOT",
    "SNAPSHOT_TOOL",
    "THOUGHT",
    "UNKNOWN_REPLY",
    "COUNTED_ANSWER",
    "append_progress",
    "count_call",
    "confirmed_answer",
    "APPROVE",
    "REJECT",
    "YES_WORDS",
    "DELETED",
    "DROPPED",
    "REJECTED",
    "report_text",
    "ticker",
    "WEATHER_PREAMBLE",
    "FAILURE_TEXT",
    "REFUSAL",
    "BRANCHES",
    "BRANCH_DELAY_SECONDS",
    "branch_answer",
    "CUT_OFF",
    "ModelFailure",
    "ModelRefusal",
    "broken_tool",
    "refuse_unanswered_calls",
    "ModelTurn",
    "UserMessage",
    "get_weather",
    "model_turn",
    "tokens",
    "weather_answer",
    "weather_result",
]

WEATHER_TOOL = "get_weather"
TICKER_TOOL = "ticker"
BROKEN_TOOL = "broken_tool"
BROKEN_TOOL_ERROR = "the stand-in tool failed on purpose"
COUNT_TOOL = "count_call"
COUNTED_ANSWER = "Counted."
CONFIRM_TOOL = "confirm_action"
CARD_CONFIRM_TOOL = "confirm_with_card"
JUDGED_TOOL = "delete_cache"
STANDARD_TOOL = "drop_table"
APPROVE = "approve"
REJECT = "reject"
"""The action ids of the buttons ``confirm_with_card`` shows."""
YES_WORDS = frozenset({"yes", "sure", "go ahead"})
"""What the agent takes a typed answer to mean yes: its own choice, not the SDK's."""
DELETED = "deleted"
DROPPED = "dropped"
REJECTED = "rejected"
"""What the model says a tool ADK confirms gave back when ADK rejected the call."""
SIGN_IN_TOOL = "sign_in"
ASK_LATER_TOOL = "ask_later"
REPORT_TOOL = "save_report"
ARTIFACT_NAMES_TOOL = "artifact_names"
REMEMBER_TOOL = "remember"
MEMORIES_TOOL = "memories"
RECALL_MEMORY_TOOL = "recall_memory"
STATE_FILES_TOOL = "state_files"
SNAPSHOT_TOOL = "snapshot"
SLOW_WORDS = 600
SLOW_DELAY_SECONDS = 0.05
TICKER_SECONDS = 60
REPORT_SAVED = "Report saved."
REPORT_FILENAME = "report.txt"
THOUGHT = "The user wants a short answer."
NOTED = "Noted."
ATTACHED = "Here is the file."
ATTACHMENT = ("attached.pdf", "application/pdf", b"%PDF-1.7\n" + b"attached " * 8)
"""The file ``attach`` answers with: its name, media type and content."""
SNAPSHOT = ("image/png", b"\x89PNG\r\n\x1a\n" + b"snapshot" * 4)
"""The image ``snapshot`` returns: its media type and content."""
WEATHER_PREAMBLE = "Checking the weather."
RECALL_PREFIX = "You said: "
UNKNOWN_REPLY = "I do not know that one."
FAILURE_TEXT = "the stand-in model failed on purpose"
REFUSAL = ("SAFETY", "The response was blocked.")
"""The error code and message ``refuse`` answers with."""
CUT_OFF = ("MAX_TOKENS", "Maximum tokens reached")
"""The error code and message ``cut-off`` ends its response with."""


BRANCHES = ("left", "right")
"""The branches of an agent that runs two models at once."""
BRANCH_WORDS = 4
BRANCH_DELAY_SECONDS = 0.02
"""Between a branch's words, so the two streams interleave."""


def branch_answer(branch: str) -> str:
    """What a branch's model says."""
    return " ".join(f"{branch}{index}" for index in range(BRANCH_WORDS))


class ModelFailure(RuntimeError):
    """What ``fail-after`` raises, from inside the model call."""


REFUSED_MEDIA_TYPE = "video/x-refused"
"""The media type of a file the model does not take."""


class ModelRefusal(Exception):
    """A model service's refusal of what a request carries: HTTP 400, before any answer."""

    status_code = 400


def refuse_files(media_types: Iterable[Optional[str]]) -> None:
    """Refuse the request when it carries a file of ``REFUSED_MEDIA_TYPE``.

    Raises:
        ModelRefusal: One of ``media_types``, the types of the request's
            files, is ``REFUSED_MEDIA_TYPE``.
    """
    if REFUSED_MEDIA_TYPE in media_types:
        raise ModelRefusal(f"The model does not take files of type {REFUSED_MEDIA_TYPE}.")


def refuse_unanswered_calls(conversation: Iterable[tuple[str, Optional[str]]]) -> None:
    """Refuse a conversation in which a tool call has no result before the message after it.

    OpenAI's Chat Completions refuses such a request with HTTP 400, and so
    does Anthropic's Messages API: each call the model made must have the
    tool's result before the conversation goes on.

    Args:
        conversation: The request's messages in order, piece by piece:
            ``("call", id)`` for a tool call, ``("result", id)`` for a tool's
            result, and ``("message", None)`` for anything else.

    Raises:
        ModelRefusal: A call has no result before what follows it.
    """
    waiting: list[str] = []
    for kind, call_id in conversation:
        if kind == "call" and call_id:
            waiting.append(call_id)
        elif kind == "result":
            if call_id in waiting:
                waiting.remove(call_id)
        elif waiting:
            raise ModelRefusal(f"The tool calls {waiting} have no result before the next message.")
    if waiting:
        raise ModelRefusal(f"The tool calls {waiting} have no result.")


def get_weather(city: str) -> str:
    """Report the weather in a city.

    Args:
        city: The city to report on.
    """
    return weather_result(city)


async def ticker(path: str) -> str:
    """Append a tick to a file every few milliseconds, for a minute.

    Args:
        path: The file to append to.
    """
    loops = int(TICKER_SECONDS / SLOW_DELAY_SECONDS)
    for _ in range(loops):
        append_progress(path, "tick\n")
        await asyncio.sleep(SLOW_DELAY_SECONDS)
    return "ticked"


def broken_tool(city: str) -> str:
    """Report the weather in a city, failing the way a tool's own bug does.

    Args:
        city: The city to report on.
    """
    raise RuntimeError(BROKEN_TOOL_ERROR)


def count_call(path: str) -> str:
    """Record one call of this tool.

    Args:
        path: The file each call appends a line to.
    """
    append_progress(path, "call\n")
    return "counted"


def append_progress(path: Optional[str], text: str) -> None:
    """Record progress where a scenario can see it."""
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)


def report_text(title: str) -> str:
    """The content of the artifact ``save_report`` saves."""
    return f"Report: {title}"


def confirmed_answer(answer: str) -> str:
    """What the model says once the user answered ``confirm_action``."""
    return f"Done: {answer}"


def weather_result(city: str) -> str:
    """What the tool returns for a city."""
    return f"sunny in {city}"


def weather_answer(city: str) -> str:
    """What the model says once it has the tool's result."""
    return f"It is {weather_result(city)}."


@dataclass(frozen=True)
class UserMessage:
    """A user message, reduced to what the script reads from it.

    Attributes:
        text: Its text parts, joined.
        parts: One description per part, in the form ``inputs`` answers
            with: ``{"type": "text", "text": ...}`` or ``{"type": "file",
            "mime_type": ..., "size": ...}`` / ``{..., "url": ...}``.
    """

    text: str
    parts: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class ModelTurn:
    """One model call's answer.

    Attributes:
        text: What the model says, streamed a word at a time.
        tool_call: ``(name, args)`` of a tool to call after the text, if any.
        fail_after: Raise ``ModelFailure`` after this many words, if set.
        delay: Seconds to wait before each word.
        progress_path: A file each word is appended to as it streams.
        thought: Reasoning the model streams before its text, if any.
        error: ``(code, message)`` the response ends with after its text, for
            a framework whose model reports an error in its response.
        file: ``(name, media type, content)`` of a file the answer carries
            inline after its text, if any.
    """

    text: str = ""
    tool_call: Optional[tuple[str, dict[str, Any]]] = None
    fail_after: Optional[int] = None
    delay: float = 0.0
    progress_path: Optional[str] = None
    thought: str = ""
    error: Optional[tuple[str, str]] = None
    file: Optional[tuple[str, str, bytes]] = None


MASK_COMMAND = "mask"


def masked(text: str) -> str:
    """``text`` with every digit masked: what the agents' step after the model makes of an answer to ``mask``."""
    return re.sub(r"\d", "#", text)


def masks(user_text: str) -> bool:
    """Whether the agents' step after the model masks the answer to this user message: ``mask <text>``."""
    return user_text.strip().partition(" ")[0] == MASK_COMMAND


def tokens(text: str) -> list[str]:
    """The pieces a text streams in: one word each, with its trailing space."""
    return re.findall(r"\S+\s*", text)


def model_turn(
    user: UserMessage,
    *,
    tool_results: list[str],
    earlier_user_texts: list[str],
    instruction: str = "",
    tool_media: Sequence[dict[str, Any]] = (),
) -> ModelTurn:
    """What the model answers.

    Args:
        user: The latest user message.
        tool_results: What tools returned since that message, in order.
        earlier_user_texts: The user's earlier messages in the context.
        instruction: The system instruction the model was given, if any.
        tool_media: The media in the request's function responses, each
            ``{"mime_type": ..., "size": ...}`` when its content came with
            the request or ``{"mime_type": ..., "url": ...}`` when only its
            address did.
    """
    # The command is the first text part: a data part arrives as text too,
    # and joined onto it would change the command.
    first_text = next((part["text"] for part in user.parts if part.get("type") == "text"), user.text)
    command, _, argument = first_text.strip().partition(" ")
    argument = argument.strip()

    if command in ("say", MASK_COMMAND):
        return ModelTurn(text=argument)
    if command in ("weather", "tool-only"):
        if tool_results:
            return ModelTurn(text=weather_answer(argument))
        preamble = WEATHER_PREAMBLE if command == "weather" else ""
        return ModelTurn(text=preamble, tool_call=(WEATHER_TOOL, {"city": argument}))
    if command == "recall":
        return ModelTurn(text=RECALL_PREFIX + " | ".join(earlier_user_texts))
    if command == "inputs":
        return ModelTurn(text=json.dumps(list(user.parts), sort_keys=True))
    if command == "fail-after":
        count = int(argument or "1")
        return ModelTurn(text=" ".join(f"word{index}" for index in range(count + 5)), fail_after=count)
    if command == "slow-say":
        return ModelTurn(
            text=" ".join(f"word{index}" for index in range(SLOW_WORDS)),
            delay=SLOW_DELAY_SECONDS,
            progress_path=argument,
        )
    tools = {
        "slow-tool": (TICKER_TOOL, {"path": argument}, lambda result: result),
        "broken-tool": (BROKEN_TOOL, {"city": argument}, lambda result: result),
        "confirm": (CONFIRM_TOOL, {"action": argument}, confirmed_answer),
        "confirm-card": (CARD_CONFIRM_TOOL, {"action": argument}, confirmed_answer),
        "delete-cache": (JUDGED_TOOL, {}, lambda result: confirmed_answer(result or REJECTED)),
        "drop-table": (STANDARD_TOOL, {}, lambda result: confirmed_answer(result or REJECTED)),
        "sign-in": (SIGN_IN_TOOL, {"service": argument}, lambda result: str(result)),
        "ask-later": (ASK_LATER_TOOL, {"topic": argument}, confirmed_answer),
        "report": (REPORT_TOOL, {"title": argument}, lambda result: REPORT_SAVED),
        "artifacts": (ARTIFACT_NAMES_TOOL, {}, lambda result: result),
        "remember": (REMEMBER_TOOL, {"note": argument}, lambda result: NOTED),
        "memories": (MEMORIES_TOOL, {}, lambda result: result),
        "search-memory": (RECALL_MEMORY_TOOL, {"query": argument}, lambda result: result),
        "state-files": (STATE_FILES_TOOL, {}, lambda result: result),
        "snapshot": (SNAPSHOT_TOOL, {}, lambda result: json.dumps(list(tool_media))),
    }
    if command in tools:
        name, args, answer = tools[command]
        if tool_results:
            return ModelTurn(text=answer(tool_results[-1]))
        return ModelTurn(tool_call=(name, args))
    if command == "attach":
        return ModelTurn(text=ATTACHED, file=ATTACHMENT)
    if command == "tool-media":
        return ModelTurn(text=json.dumps(list(tool_media)))
    if command == "instruction":
        return ModelTurn(text=instruction)
    if command == "think":
        return ModelTurn(text=argument, thought=THOUGHT)
    if command == "counted":
        if tool_results:
            return ModelTurn(text=COUNTED_ANSWER)
        return ModelTurn(text=WEATHER_PREAMBLE, tool_call=(COUNT_TOOL, {"path": argument}))
    if command == "fail-after-tool":
        if tool_results:
            count = int(argument or "1")
            return ModelTurn(text=" ".join(f"word{index}" for index in range(count + 5)), fail_after=count)
        return ModelTurn(text=WEATHER_PREAMBLE, tool_call=(WEATHER_TOOL, {"city": "Kyiv"}))
    if command == "refuse":
        return ModelTurn(error=REFUSAL)
    if command == "cut-off":
        count = int(argument or "1")
        return ModelTurn(text=" ".join(f"word{index}" for index in range(count)), error=CUT_OFF)
    return ModelTurn(text=UNKNOWN_REPLY)


class Forecast(BaseModel):
    """The answer the structured agents give: the forecast for the city the user names."""

    city: str
    degrees: int


FORECAST_DEGREES = 5
"""The temperature every forecast reports."""


def forecast_for(text: str) -> dict[str, Any]:
    """The forecast the structured agents answer ``forecast <city>`` with, as a ``Forecast`` dumps it."""
    return Forecast(city=text.removeprefix("forecast ").strip(), degrees=FORECAST_DEGREES).model_dump()

