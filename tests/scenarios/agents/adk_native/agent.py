"""An ordinary ADK agent, built the way ADK documents it.

An ``LlmAgent`` with a plain Python function as its tool. The input is the
invocation's ``user_content`` as ADK assembles it into the model request,
and the answer is the model's own response: no ``Thread``, no inbox. ADK runs
the function call, feeds the response back and calls the model again; the
session carries the conversation between turns. The one thing of Aion's a
tool uses is a card: ``confirm_with_card`` shows its question on one, with
two buttons, through ``emit_card``.

Confirmations are ADK's own, answered either ADK's way or the agent's: a
``ToolConfirmation`` the client sends as a data part is taken as it is, and
any other answer - a typed word, a pressed button's ``actionId`` - reaches the
agent unconfirmed in the confirmation's payload, where ``agreed`` reads it. ``confirm_action`` and
``confirm_with_card`` ask for themselves and read it when ADK runs them
again; ``delete_cache`` is confirmed by ADK, and ``judge_confirmation``, the
agent's ``before_tool_callback``, judges its answer before ADK checks it;
``drop_table`` is confirmed by ADK and by ADK's own object only.
``ask_later`` is a ``LongRunningFunctionTool`` whose function returns
nothing: the run pauses on its call until the user's answer arrives as the
call's response.

The model is ``native_script`` behind ``BaseLlm``, streaming the way
``BaseLlm.generate_content_async`` describes SSE: partial chunks, then one
aggregated response. See ``native_script`` for what it answers. The agent's
``after_model_callback``, ``mask_after_model``, leaves the response as it is
unless the script says to mask it.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator
from typing import Any, Optional

from aion.adk.authoring import emit_card, inline_files_before_model
from aion.adk.authoring.models import _file_inlining_lite_llm
from aion.adk.authoring.invocation import get_adk_emitter
from aion.core.agent.invocation.card import Actions, Button, Card, Text
from fastapi.openapi.models import APIKey, APIKeyIn
from google.adk.agents import LlmAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.auth.auth_credential import AuthCredential, AuthCredentialTypes
from google.adk.auth.auth_tool import AuthConfig
from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.adk.tools import FunctionTool, ToolContext
from google.adk.tools.long_running_tool import LongRunningFunctionTool
from google.adk.tools.tool_confirmation import ToolConfirmation
from google.genai import types

from tests.scenarios.agents.native_script import (
    APPROVE,
    Forecast,
    forecast_for,
    DELETED,
    DROPPED,
    REJECT,
    YES_WORDS,
    FAILURE_TEXT,
    masked,
    masks,
    REPORT_FILENAME,
    SNAPSHOT,
    ModelFailure,
    ModelTurn,
    UserMessage,
    append_progress,
    broken_tool,
    count_call,
    get_weather,
    model_turn,
    refuse_files,
    refuse_unanswered_calls,
    report_text,
    ticker,
    tokens,
)

__all__ = [
    "ForecastLlm",
    "ScriptedLlm",
    "create_agent",
    "create_async_agent",
    "create_file_inlining_agent",
    "create_provider_strategy_agent",
    "create_refused_files_agent",
    "create_tool_strategy_agent",
]

AGENT_NAME = "native_agent"

LAST_ANSWER_KEY = "last_answer"
NOTE_KEY = "note"

INSTRUCTION = (
    "Answer the user. Use get_weather for the weather. "
    f"Last answer: {{{LAST_ANSWER_KEY}?}}. Note: {{{NOTE_KEY}?}}."
)
"""ADK fills the ``{key?}`` placeholders from session state on every call,
which is how a scenario can see what ``output_key`` and a tool's state write
left there: ``instruction`` has the model answer with what it received."""


def _is_user_turn(content: types.Content) -> bool:
    """A message the user wrote, rather than a function response ADK sends as "user"."""
    return content.role == "user" and any(
        part.function_response is None for part in content.parts or []
    )


def _text(content: types.Content) -> str:
    return "".join(part.text or "" for part in content.parts or [] if not part.thought)


def _parts(content: types.Content) -> tuple[dict[str, Any], ...]:
    """The user message's parts, as ``inputs`` describes them."""
    described: list[dict[str, Any]] = []
    for part in content.parts or []:
        if part.text is not None:
            described.append({"type": "text", "text": part.text})
        elif part.inline_data is not None:
            described.append(
                {
                    "type": "file",
                    "mime_type": part.inline_data.mime_type,
                    "size": len(part.inline_data.data or b""),
                }
            )
        elif part.file_data is not None:
            described.append(
                {"type": "file", "mime_type": part.file_data.mime_type, "url": part.file_data.file_uri}
            )
        else:
            described.append({"type": "other"})
    return tuple(described)


def _tool_media(contents: list[types.Content]) -> list[dict[str, Any]]:
    """The media in the function responses of a request, as ``tool-media`` describes them."""
    described: list[dict[str, Any]] = []
    for content in contents:
        for part in content.parts or []:
            response = part.function_response
            for media in (response.parts or []) if response is not None else []:
                if media.inline_data is not None:
                    described.append({"mime_type": media.inline_data.mime_type, "size": len(media.inline_data.data or b"")})
                elif media.file_data is not None:
                    described.append({"mime_type": media.file_data.mime_type, "url": media.file_data.file_uri})
    return described


def _media_types(contents: list[types.Content]) -> list[Optional[str]]:
    """The media types of the files the contents carry, a function response's media included."""
    types_: list[Optional[str]] = []
    for content in contents:
        for part in content.parts or []:
            media = list(part.function_response.parts or []) if part.function_response is not None else [part]
            for item in media:
                if item.inline_data is not None:
                    types_.append(item.inline_data.mime_type)
                elif item.file_data is not None:
                    types_.append(item.file_data.mime_type)
    return types_


def _conversation(contents: list[types.Content]) -> list[tuple[str, Optional[str]]]:
    """The request's contents as ``refuse_unanswered_calls`` reads them, part by part."""
    pieces: list[tuple[str, Optional[str]]] = []
    for content in contents:
        for part in content.parts or []:
            if part.function_call is not None:
                pieces.append(("call", part.function_call.id))
            elif part.function_response is not None:
                pieces.append(("result", part.function_response.id))
            else:
                pieces.append(("message", None))
    return pieces


def _turn(request: LlmRequest) -> ModelTurn:
    """Read the request's contents the way the script needs them."""
    contents = request.contents or []
    latest = max(index for index, content in enumerate(contents) if _is_user_turn(content))
    user = contents[latest]
    results = [
        str((part.function_response.response or {}).get("result", ""))
        for content in contents[latest + 1:]
        for part in content.parts or []
        if part.function_response is not None
    ]
    system = request.config.system_instruction if request.config else None
    return model_turn(
        UserMessage(text=_text(user), parts=_parts(user)),
        tool_results=results,
        earlier_user_texts=[_text(content) for content in contents[:latest] if _is_user_turn(content)],
        instruction=system if isinstance(system, str) else "",
        tool_media=_tool_media(contents),
    )


def _response(parts: list[types.Part], *, partial: bool) -> LlmResponse:
    return LlmResponse(content=types.Content(role="model", parts=parts), partial=partial)


class ScriptedLlm(BaseLlm):
    """A model that answers from ``native_script``, streaming under SSE."""

    model: str = "scripted"

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        refuse_files(_media_types(llm_request.contents or []))
        refuse_unanswered_calls(_conversation(llm_request.contents or []))
        turn = _turn(llm_request)
        final: list[types.Part] = []
        if turn.thought:
            final.append(types.Part(text=turn.thought, thought=True))
        if stream:
            for piece in tokens(turn.thought):
                yield _response([types.Part(text=piece, thought=True)], partial=True)
            for index, piece in enumerate(tokens(turn.text)):
                if turn.fail_after is not None and index == turn.fail_after:
                    raise ModelFailure(FAILURE_TEXT)
                if turn.delay:
                    await asyncio.sleep(turn.delay)
                append_progress(turn.progress_path, piece)
                yield _response([types.Part(text=piece)], partial=True)
        elif turn.fail_after is not None:
            raise ModelFailure(FAILURE_TEXT)
        if turn.text:
            final.append(types.Part(text=turn.text))
        if turn.file:
            name, media_type, content = turn.file
            final.append(types.Part(inline_data=types.Blob(data=content, mime_type=media_type, display_name=name)))
        if turn.tool_call is not None:
            name, args = turn.tool_call
            final.append(
                types.Part(
                    function_call=types.FunctionCall(
                        name=name, args=args, id=f"call-{uuid.uuid4().hex[:8]}"
                    )
                )
            )
        if turn.error is not None:
            # As ADK's own models end such a response: what was said so far,
            # if anything, with the error beside it.
            code, message = turn.error
            yield LlmResponse(
                content=types.Content(role="model", parts=final) if final else None,
                error_code=code,
                error_message=message,
                partial=False,
            )
            return
        yield _response(final, partial=False)


class ForecastLlm(BaseLlm):
    """A model that answers with the forecast, in the form ADK asks of an agent with an ``output_schema``.

    With the schema as the response's (``response_schema``) it writes the
    forecast as JSON text, streamed; when ADK gives it ``set_model_response``
    instead - an agent with tools, on a model that cannot answer with a
    schema and call tools at once - it calls that tool with the forecast.
    """

    model: str = "forecast"

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        user = next(content for content in reversed(llm_request.contents or []) if _is_user_turn(content))
        forecast = forecast_for(_text(user))
        if "set_model_response" in (llm_request.tools_dict or {}):
            call = types.FunctionCall(name="set_model_response", args=forecast, id=f"call-{uuid.uuid4().hex[:8]}")
            yield _response([types.Part(function_call=call)], partial=False)
            return
        text = json.dumps(forecast)
        if stream:
            for piece in tokens(text):
                yield _response([types.Part(text=piece)], partial=True)
        yield _response([types.Part(text=text)], partial=False)


def create_tool_strategy_agent() -> LlmAgent:
    """An ``LlmAgent`` whose answer is a ``Forecast``, with a tool: ADK has the model answer through ``set_model_response``."""
    return LlmAgent(name=AGENT_NAME, model=ForecastLlm(), output_schema=Forecast, tools=[get_weather])


def create_provider_strategy_agent() -> LlmAgent:
    """An ``LlmAgent`` whose answer is a ``Forecast``, without tools: the model writes it as JSON by the schema."""
    return LlmAgent(name=AGENT_NAME, model=ForecastLlm(), output_schema=Forecast)


async def save_report(title: str, tool_context: ToolContext) -> str:
    """Save a report as an artifact.

    Args:
        title: What the report is about.
    """
    version = await tool_context.save_artifact(REPORT_FILENAME, types.Part(text=report_text(title)))
    return f"saved version {version}"


async def artifact_names(tool_context: ToolContext) -> str:
    """List the names of the artifacts of the conversation, as JSON."""
    return json.dumps(await tool_context.list_artifacts())


def state_files(tool_context: ToolContext) -> str:
    """Describe every file the session holds, a tool's media included: its address, and whether its content is inline."""
    files = []
    for event in tool_context._invocation_context.session.events:
        for part in (event.content.parts or []) if event.content is not None else []:
            response = part.function_response
            for file in [part, *((response.parts or []) if response is not None else [])]:
                if file.file_data is not None or file.inline_data is not None:
                    files.append({"url": file.file_data.file_uri if file.file_data else None, "inline": file.inline_data is not None})
    return json.dumps(files)


def snapshot() -> types.Part:
    """Take a snapshot of the screen."""
    media_type, content = SNAPSHOT
    return types.Part.from_bytes(data=content, mime_type=media_type)


def remember(note: str, tool_context: ToolContext) -> str:
    """Remember a note in session state.

    Args:
        note: What to remember.
    """
    tool_context.state[NOTE_KEY] = note
    return "remembered"


def confirm_action(action: str, tool_context: ToolContext) -> str:
    """Ask the user to confirm an action, and report what they answered.

    ADK's own confirmation: the first call asks and the run pauses; ADK
    calls the tool again with the user's answer once it arrives. An answer
    that is not ADK's confirmation object arrives unconfirmed, as typed, in
    the confirmation's payload, and this tool decides what it means.

    Args:
        action: What is about to be done.
    """
    confirmation = tool_context.tool_confirmation
    if confirmation is None:
        tool_context.request_confirmation(hint=f"Proceed with {action}?")
        return "waiting for confirmation"
    return "yes" if agreed(confirmation) else "no"


def confirm_with_card(action: str, tool_context: ToolContext) -> str:
    """Show the question on a card with two buttons, ask to confirm, and report the answer.

    Args:
        action: What is about to be done.
    """
    confirmation = tool_context.tool_confirmation
    if confirmation is None:
        question = f"Proceed with {action}?"
        emit_card(
            get_adk_emitter(),
            Card("Confirmation")
            .add(Text(question))
            .add(Actions().add(Button("Yes", id=APPROVE, style="primary")).add(Button("No", id=REJECT))),
        )
        tool_context.request_confirmation(hint=question)
        return "waiting for confirmation"
    return "yes" if agreed(confirmation) else "no"


def delete_cache() -> str:
    """Delete the build cache. ADK asks the user first; the agent judges the answer."""
    return DELETED


def drop_table() -> str:
    """Drop the table. ADK asks the user first; only ADK's own confirmation confirms it."""
    return DROPPED


def agreed(confirmation: ToolConfirmation) -> bool:
    """This agent's reading of an answer: ADK's object as it says, a pressed button by its id, a word from its list.

    A pressed card button arrives as its ``actionId``, in the payload's text
    as a typed word does.
    """
    if confirmation.confirmed:
        return True
    answer = confirmation.payload if isinstance(confirmation.payload, dict) else {}
    said = str(answer.get("text", "")).strip().lower()
    return said == APPROVE or said in YES_WORDS


def judge_confirmation(tool: Any, args: dict[str, Any], tool_context: ToolContext) -> None:
    """Read the answer to ``delete_cache``'s confirmation the agent's way, before ADK checks it."""
    confirmation = tool_context.tool_confirmation
    if tool.name == delete_cache.__name__ and confirmation is not None:
        confirmation.confirmed = agreed(confirmation)
    return None


def ask_later(topic: str) -> None:
    """Ask the user about a topic; their answer arrives later, as this call's response.

    Args:
        topic: What the user is asked about.
    """
    return None


def sign_in(service: str, tool_context: ToolContext) -> str:
    """Sign in to a service, asking the user for its key.

    Args:
        service: The service to sign in to.
    """
    tool_context.request_credential(
        AuthConfig(
            auth_scheme=APIKey(**{"in": APIKeyIn.header, "name": "X-Api-Key"}),
            raw_auth_credential=AuthCredential(auth_type=AuthCredentialTypes.API_KEY, api_key=""),
        )
    )
    return f"waiting for a key to {service}"


async def recall_memory(query: str, tool_context: ToolContext) -> str:
    """Search what was kept in memory in the user's earlier conversations.

    Args:
        query: The words to look for.
    """
    found = await tool_context.search_memory(query)
    texts = {part.text for memory in found.memories for part in memory.content.parts or () if part.text}
    return " | ".join(sorted(texts))


def mask_after_model(callback_context: CallbackContext, llm_response: LlmResponse) -> Optional[LlmResponse]:
    """The agent's own step after the model: for ``mask``, the whole response with its digits masked.

    ADK calls it with each chunk of a streamed response and again with the
    whole one; a filter that judges the whole answer, as a PII filter does,
    leaves the chunks as they are.
    """
    user = callback_context.user_content
    if llm_response.partial or llm_response.content is None or user is None or not masks(_text(user)):
        return None
    parts = [
        types.Part(text=masked(part.text)) if part.text and not part.thought else part
        for part in llm_response.content.parts or []
    ]
    return llm_response.model_copy(update={"content": types.Content(role="model", parts=parts)})


async def keep_in_memory(callback_context: CallbackContext) -> None:
    """Keep the conversation in memory after every turn, the way ADK has an agent do it."""
    await callback_context.add_session_to_memory()


def create_agent() -> LlmAgent:
    """Build the agent: a model, its tools, and an answer kept in state."""
    return _build_agent()


async def create_async_agent() -> LlmAgent:
    """The same agent from an ``async def`` factory, as one that awaits while it builds - loading MCP tools, say."""
    await asyncio.sleep(0)
    return _build_agent()


def create_file_inlining_agent() -> LlmAgent:
    """The same agent, sending the files of a request to the model by their content.

    The one thing of Aion's an agent with its own model needs for that: the
    ``inline_files_before_model`` callback.
    """
    return _build_agent(before_model_callback=inline_files_before_model)


def create_refused_files_agent() -> LlmAgent:
    """The same agent with its model behind the SDK's model class, as ``aion_lite_llm`` builds it.

    The SDK's model class sends the files of a request by their content and
    leaves out a file the model refuses, with a note in its place.
    """
    return _build_agent(model=_file_inlining_lite_llm(ScriptedLlm)())


def _build_agent(*, model: Optional[BaseLlm] = None, **kwargs: Any) -> LlmAgent:
    return LlmAgent(
        name=AGENT_NAME,
        model=model or ScriptedLlm(),
        instruction=INSTRUCTION,
        tools=[
            get_weather, ticker, broken_tool, save_report, artifact_names, remember, count_call, confirm_action,
            confirm_with_card, state_files, snapshot, recall_memory,
            FunctionTool(delete_cache, require_confirmation=True),
            FunctionTool(drop_table, require_confirmation=True),
            sign_in,
            LongRunningFunctionTool(func=ask_later),
        ],
        output_key=LAST_ANSWER_KEY,
        before_tool_callback=judge_confirmation,
        after_model_callback=mask_after_model,
        after_agent_callback=keep_in_memory,
        **kwargs,
    )
