"""Google ADK model helpers backed by the Aion model API."""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import TYPE_CHECKING, Any, Optional, Union

from aion.api import aion_openai_config
from aion.api._audio import chat_audio_format
from aion.api.callback_errors import reraise_callback_error
from aion.core.agent.model_files import place_held_documents
from aion.core.exceptions import TaskFailedError
from aion.core.runtime import AionRuntimeContext, get_aion_runtime_context
from aion.api.model_service_client import (
    aion_jwt_api_key,
    aion_model_api_key,
    aion_model_request_headers,
)

if TYPE_CHECKING:
    from google.adk.models.lite_llm import LiteLlm

ModelChoice = Callable[
    [Optional[AionRuntimeContext]],
    Union[Optional[str], Awaitable[Optional[str]]],
]
"""Picks the model of one request from the Aion runtime context of its turn.

A plain function or an ``async def`` one. It receives ``None`` when the agent
runs outside an Aion server, and returns a model ID from the catalog, or
``None`` when the turn chooses no model.
"""

CHOSEN_PER_REQUEST = "aion-model-chosen-per-request"
"""The model name a ``LiteLlm`` built from a ``ModelChoice`` carries.

Every request is sent to the model the choice names; this name never
reaches the model service.
"""


def _aion_lite_llm_client(base_client_type: type[Any]) -> Any:
    """Create a LiteLLM client that resolves Aion JWTs per request and streams every request.

    Aion's model service answers every request with a stream, a request
    without one included, and LiteLLM cannot read that as the answer to a
    request without one. A request without a stream - ADK's own, such as
    the run of an agent behind an ``AgentTool``, or a run without
    ``StreamingMode.SSE`` - is streamed, read to its end, and answered with
    the response its chunks make (``_assembled``).

    Every request also skips LiteLLM's MCP gateway (``_skip_mcp_handler``).
    LiteLLM imports the gateway for any request with tools, and since
    LiteLLM 1.103 that import needs an mcp release ``langchain-mcp-adapters``
    does not allow, so with both frameworks installed every such request
    failed before it was sent. The gateway serves only MCP tools that name
    LiteLLM's proxy, and ADK sends a model its tools as functions.
    """

    class AionLiteLlmClient(base_client_type):
        def completion(
            self,
            *,
            model: str,
            messages: list[Any],
            tools: list[Any] | None = None,
            **kwargs: Any,
        ) -> Any:
            import litellm

            request_kwargs = dict(kwargs)
            # Resolve runtime values at call time: the bearer token may refresh
            # between completions, and principal headers depend on the active
            # Aion runtime context for this request.
            request_kwargs["api_key"] = aion_model_api_key()
            request_kwargs["extra_headers"] = aion_model_request_headers(
                request_kwargs.get("extra_headers")
            )
            request_kwargs.setdefault("num_retries", 0)
            messages = _model_messages(messages)
            streamed = bool(request_kwargs.get("stream"))
            request_kwargs["stream"] = True
            request_kwargs["_skip_mcp_handler"] = True
            try:
                result = litellm.completion(
                    model=_routed(model), messages=messages, tools=tools, **request_kwargs,
                )
                if streamed:
                    return _callback_stream(result)
                return _assembled(list(_callback_stream(result)))
            except Exception as error:
                reraise_callback_error(error)
                raise

        async def acompletion(
            self,
            *,
            model: str,
            messages: list[Any],
            tools: list[Any] | None = None,
            **kwargs: Any,
        ) -> Any:
            import litellm

            request_kwargs = dict(kwargs)
            # Resolve runtime values at call time: the bearer token may refresh
            # between completions, and principal headers depend on the active
            # Aion runtime context for this request.
            request_kwargs["api_key"] = await aion_jwt_api_key()
            request_kwargs["extra_headers"] = aion_model_request_headers(
                request_kwargs.get("extra_headers")
            )
            request_kwargs.setdefault("num_retries", 0)
            messages = _model_messages(messages)
            streamed = bool(request_kwargs.get("stream"))
            request_kwargs["stream"] = True
            request_kwargs["_skip_mcp_handler"] = True
            try:
                result = await litellm.acompletion(
                    model=_routed(model), messages=messages, tools=tools, **request_kwargs,
                )
                if streamed:
                    return _async_callback_stream(result)
                return _assembled([chunk async for chunk in _async_callback_stream(result)])
            except Exception as error:
                reraise_callback_error(error)
                raise

    return AionLiteLlmClient()


def _model_messages(messages: list[Any]) -> list[Any]:
    """Convert older ADK inline audio URLs using the already encoded bytes."""
    result = []
    for message in place_held_documents(messages):
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            parts = [_audio_part(part) for part in content]
            if any(new is not old for new, old in zip(parts, content)):
                message = {**message, "content": parts}
        result.append(message)
    return result


def _audio_part(part: Any) -> Any:
    if not isinstance(part, dict) or part.get("type") != "audio_url":
        return part
    audio = part.get("audio_url")
    url = audio.get("url") if isinstance(audio, dict) else None
    if not isinstance(url, str) or not url.startswith("data:audio/"):
        return part
    header, comma, data = url[5:].partition(",")
    if not comma or not header.lower().endswith(";base64"):
        return part
    return {"type": "input_audio", "input_audio": {"format": chat_audio_format(header), "data": data}}


def _routed(model: str) -> str:
    """Name ``model`` for LiteLLM so that the model service receives the id as it is.

    LiteLLM reads the first segment of a model name as the provider and
    sends the rest. Aion's model service speaks the OpenAI protocol, and its
    catalog ids have segments of their own (``openai/gpt-...``), so the id is
    given the ``openai/`` provider segment for LiteLLM to take off again.
    """
    return f"openai/{model}"


def _assembled(chunks: list[Any]) -> Any:
    """The response the chunks of a streamed request make, as LiteLLM answers a request without a stream.

    A stream without chunks makes an empty response, as a request without a
    stream gets when the model answers nothing.
    """
    import litellm

    return litellm.stream_chunk_builder(chunks) or litellm.ModelResponse()


def _callback_stream(stream: Any) -> Iterator[Any]:
    """Translate iteration-time errors without buffering or retrying output."""
    try:
        yield from stream
    except Exception as error:
        reraise_callback_error(error)
        raise
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            close()


async def _async_callback_stream(stream: Any) -> AsyncIterator[Any]:
    """Keep asynchronous stream errors actionable and release the connection."""
    try:
        async for chunk in stream:
            yield chunk
    except Exception as error:
        reraise_callback_error(error)
        raise
    finally:
        close = getattr(stream, "aclose", None)
        if close is not None:
            await close()


def aion_lite_llm(
    model: Union[str, ModelChoice],
    **kwargs: Any,
) -> LiteLlm:
    """Create a Google ADK ``LiteLlm`` instance configured for Aion.

    The model is a catalog ID, or a function that picks it for each request.
    A function suits a model that is not known when the agent is built - one
    the deployment selects in the environment's configuration, which arrives
    with every turn:

        def environment_model(runtime):
            environment = runtime.get_environment() if runtime else None
            return environment.get_configuration_variable("model") if environment else None

        LlmAgent(name="assistant", model=aion_lite_llm(environment_model))

    The function is called before every request, on the event loop, with the
    Aion runtime context of the turn (``None`` outside an Aion server). An
    ``async def`` function is awaited, so it may wait for I/O; a plain one
    must not block. A model the agent's ``before_model_callback`` writes into
    the request is kept; the function is not called for that request. ADK
    tells what a model can do from the name the ``LiteLlm`` carries, which
    for a function is ``CHOSEN_PER_REQUEST``: an agent with both an
    ``output_schema`` and tools gets ADK's handling for a model that cannot
    combine them.

    Args:
        model: Model ID from the Aion control plane model catalog, or a
            ``ModelChoice`` that returns one for each request.
        **kwargs: Additional keyword arguments passed to ADK's ``LiteLlm``.

    Returns:
        A Google ADK ``LiteLlm`` instance backed by Aion's model proxy. It
        sends the files of a request by their content: a part that carries a
        file by its address is replaced with the file's content in every
        request (``aion.adk.authoring.files``).

    Raises:
        ImportError: If ``google-adk`` or ``litellm`` is not installed. The
            ADK extras install litellm only on Python < 3.15, the newest it
            supports.
        TaskFailedError: When a request is about to be sent, if the
            ``ModelChoice`` returns no model; the request is not sent.
    """
    try:
        from google.adk.models.lite_llm import LiteLlm, LiteLLMClient
    except ImportError as exc:
        raise ImportError(
            "aion_lite_llm requires google-adk and litellm. The ADK extras "
            "install litellm on Python < 3.15 only, the newest it supports."
        ) from exc

    config = aion_openai_config()
    model_kwargs = config.litellm_kwargs()
    model_kwargs.pop("api_key", None)
    model_kwargs["llm_client"] = _aion_lite_llm_client(LiteLLMClient)
    model_kwargs.update(kwargs)
    aion_lite_llm_class = _file_inlining_lite_llm(LiteLlm)
    if callable(model):
        return aion_lite_llm_class(model=CHOSEN_PER_REQUEST, choose_model=model, **model_kwargs)
    return aion_lite_llm_class(model=model, **model_kwargs)


async def _chosen_model(choose_model: ModelChoice) -> str:
    """The model ``choose_model`` picks for the turn running here."""
    model = choose_model(get_aion_runtime_context())
    if inspect.isawaitable(model):
        model = await model
    if not model:
        raise TaskFailedError(
            "No model was chosen for this request: the function given to "
            "aion_lite_llm() returned none, so nothing was sent to the model service."
        )
    return model


def _file_inlining_lite_llm(lite_llm: type) -> type:
    """``LiteLlm`` that sends the files of a request by their content, and leaves out a file its model refuses."""
    built = _file_inlining_classes.get(lite_llm)
    if built is not None:
        return built

    from aion.adk.authoring.files import check_request, leave_out, marks_of, prepare_request
    from aion.core.agent.left_out_files import RefusedFileSearch, is_known_refused
    from aion.core.agent.model_files import HeldDocuments, holding_documents

    class AionLiteLlm(lite_llm):
        """ADK's ``LiteLlm`` behind Aion's model service; files go to the model by their content.

        Built from a ``ModelChoice``, it names the model of each request: ADK
        writes the agent's model name into the request, and ``LiteLlm`` sends
        the request to the model it names.

        A request whose model refuses a file is made again without that
        file, a note in its place, and later requests leave the file out from
        the start; ADK sees one call (``RefusedFileSearch``). Only the try
        that goes through gives responses: the others fail before their
        first one. A request that checks one file alone is streamed whatever
        the call is.
        """

        _choose_model: Optional[ModelChoice]

        def __init__(self, *, choose_model: Optional[ModelChoice] = None, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self._choose_model = choose_model

        async def generate_content_async(self, llm_request, stream=False):
            if self._choose_model is not None and llm_request.model in (None, self.model):
                llm_request.model = await _chosen_model(self._choose_model)
            # Documents are held here and put into the request's body by the
            # client that sends it (`AionLiteLlmClient`): LiteLlm would upload
            # them to the provider's Files API otherwise.
            model = llm_request.model or self.model
            documents = HeldDocuments()
            files = await prepare_request(
                llm_request, documents=documents, unread=lambda stored: is_known_refused(model, stored)
            )
            contents = llm_request.contents
            search = RefusedFileSearch(model, [file.file for file in files])
            while True:
                left_out = search.left_out
                request = llm_request
                if left_out:
                    request = llm_request.model_copy(update={"contents": leave_out(contents, files, left_out)})
                with holding_documents(documents.without(marks_of(files, left_out))):
                    responses = super().generate_content_async(request, stream)
                    try:
                        first = await anext(responses, None)
                    except Exception as error:
                        failure = error
                    else:
                        search.succeeded()
                        if first is not None:
                            yield first
                            async for response in responses:
                                yield response
                        return
                for suspect in search.failed(failure):
                    part = next(file for file in files if file.file.key == suspect.key)
                    search.checked(suspect, await self._check_alone(model, part))

        async def _check_alone(self, model, file):
            """How a request with ``file`` alone failed, or None when the model took it.

            The request is streamed, read to its end: Aion's model service
            answers every request with a stream, which LiteLLM cannot read
            as the answer to a request without one.
            """
            request, held = check_request(model, file)
            with holding_documents(held):
                try:
                    async for _ in super().generate_content_async(request, stream=True):
                        pass
                except Exception as error:
                    return error
            return None

    _file_inlining_classes[lite_llm] = AionLiteLlm
    return AionLiteLlm


_file_inlining_classes: dict[type, type] = {}
"""The subclass built for each ``LiteLlm`` class this module was given."""


__all__ = ["CHOSEN_PER_REQUEST", "ModelChoice", "aion_lite_llm"]
