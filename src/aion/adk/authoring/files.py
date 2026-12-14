"""Sending the files of a conversation to a model by their content.

A file the server stored reaches an agent as ``file_data`` with the file's
address. The address is that of the deployment's storage - one that works
only with its authorization, or a download link with a limited lifetime -
and a model provider cannot be relied on to fetch it.
``inline_files`` replaces every such part of a model request with
``inline_data`` carrying the file's content. The session keeps the address:
the content is put into the request only.

A tool's media - an image or a document ADK, from 2.7 on, puts into the
tool's function response (``FunctionResponse.parts``) - is kept by its address too, as
``file_data`` of the function response, and ``inline_files`` gives it back its
content as ``inline_data``: that is the one form in which ADK's ``LiteLlm``
sends a tool's media to a model.

The server names the stored file behind each address in the session, in the
``custom_metadata`` of the event that holds it (``STORED_FILES_KEY``), and a
file is read by that reference. For a protected Aion Files URL the
conversation requests the content directly. For an address without a storage
reference, it looks up the file in the conversation's tasks.

The model ``aion_lite_llm`` builds does this on every call. An agent with a
model of its own uses the callback:

    from aion.adk.authoring import inline_files_before_model

    agent = LlmAgent(..., before_model_callback=inline_files_before_model)

An unreadable file or a provider refusal raises at the call that encountered
it. The application's callback can prepare a different request explicitly.

How the content then travels is the model class's own. ADK's ``LiteLlm``
puts an image, audio, video or text file into the request itself, and for an
OpenAI model uploads any other document through the provider's Files API
first, on every request. ``aion_lite_llm`` does not let it: a document is
handed to ``LiteLlm`` as a text mark, and the client that sends the finished
request puts the document into the request's body in the mark's place
(``aion.core.agent.model_files.HeldDocuments``). Aion's model service is not
a provider's Files API, and a document sent with the request leaves no copy
behind.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any, Optional

from aion.core.a2a.files import StoredFile
from aion.core.agent.model_files import HeldDocuments, read_file_for_model, stored_file_at
from google.genai import types

__all__ = ["STORED_FILES_KEY", "inline_files", "inline_files_before_model"]

STORED_FILES_KEY = "aion:files"
"""The key of an event's ``custom_metadata`` under which the server names, by
address, the stored files the event's parts link to."""

FALLBACK_MIME_TYPE = "application/octet-stream"

IN_REQUEST_MEDIA = ("image/", "audio/", "video/", "text/")
"""The media types a model class puts into the request itself; any other file is a document."""


def _address(part: Any) -> Optional[str]:
    """The address of a part - or a function response's media - that carries a file by ``http(s)`` address, or None."""
    file_data = part.file_data
    if file_data is None or not file_data.file_uri:
        return None
    return file_data.file_uri if file_data.file_uri.startswith(("http://", "https://")) else None


def _stored_files() -> dict[str, StoredFile]:
    """The stored files the invocation's session names, by address; empty outside an invocation."""
    from aion.adk.authoring.invocation import get_adk_ctx

    ctx = get_adk_ctx()
    session = getattr(ctx, "session", None)
    stored: dict[str, StoredFile] = {}
    for event in getattr(session, "events", None) or []:
        named = (event.custom_metadata or {}).get(STORED_FILES_KEY)
        for url, payload in (named.items() if isinstance(named, dict) else ()):
            reference = StoredFile.from_metadata(payload)
            if reference is not None:
                stored[url] = reference
    return stored


def _is_document(mime_type: Optional[str]) -> bool:
    return not (mime_type or "").lower().startswith(IN_REQUEST_MEDIA)


async def inline_files(llm_request: Any, *, documents: Optional[HeldDocuments] = None) -> None:
    """Prepare fresh request contents for user attachments and tool-result media.

    Args:
        llm_request: The ADK request to prepare before sending.
        documents: Optional holder for documents to insert in the final HTTP body.

    Raises:
        TaskFailedError: An attachment could not be read. The request retains its original contents.
    """
    stored = _stored_files()
    addresses = _addresses(llm_request.contents or [])
    reads = [
        asyncio.create_task(read_file_for_model(
            url, name=name, stored=stored.get(url) or stored_file_at(url), media_type=mime_type,
        ))
        for url, (name, mime_type) in addresses.items()
    ]
    try:
        read = dict(zip(addresses, await asyncio.gather(*reads)))
    except BaseException:
        for task in reads:
            task.cancel()
        await asyncio.gather(*reads, return_exceptions=True)
        raise
    contents = []
    for content in llm_request.contents or []:
        parts = content.parts or []
        prepared = [_inline(part, documents, read) for part in parts]
        if any(new is not old for new, old in zip(prepared, parts)):
            content = content.model_copy(update={"parts": prepared})
        contents.append(content)
    llm_request.contents = contents


def _addresses(
        contents: Sequence[types.Content]
) -> dict[str, tuple[Optional[str], Optional[str]]]:
    """The addresses of the files to read, a function response's media included, each with the file's name and media type."""
    addresses: dict[str, tuple[Optional[str], Optional[str]]] = {}
    for content in contents:
        for part in content.parts or []:
            items = (getattr(part.function_response, "parts", None) or []) if part.function_response is not None else [part]
            for item in items:
                url = _address(item)
                if url is None:
                    continue
                addresses.setdefault(url, (item.file_data.display_name, item.file_data.mime_type))
    return addresses


def _inline(part: types.Part, documents: Optional[HeldDocuments], read: dict[str, bytes]) -> types.Part:
    response = part.function_response
    if response is not None:
        media = getattr(response, "parts", None) or []
        prepared = []
        for item in media:
            url = _address(item)
            if url is not None:
                blob = types.FunctionResponseBlob(
                    data=read[url], mime_type=item.file_data.mime_type or FALLBACK_MIME_TYPE,
                    display_name=item.file_data.display_name,
                )
                item = item.model_copy(update={"file_data": None, "inline_data": blob})
            prepared.append(item)
        if any(new is not old for new, old in zip(prepared, media)):
            return part.model_copy(update={"function_response": response.model_copy(update={"parts": prepared})})
        return part

    url = _address(part)
    if url is not None:
        blob = types.Blob(data=read[url], mime_type=part.file_data.mime_type or FALLBACK_MIME_TYPE,
                          display_name=part.file_data.display_name)
        part = part.model_copy(update={"file_data": None, "inline_data": blob})
    blob = part.inline_data
    if blob is not None and blob.data is not None and documents is not None and _is_document(blob.mime_type):
        return types.Part(text=documents.hold(blob.data, mime_type=blob.mime_type or FALLBACK_MIME_TYPE,
                                              name=blob.display_name))
    return part


async def inline_files_before_model(callback_context: Any, llm_request: Any) -> None:
    """``before_model_callback`` that sends the request's files by their content."""
    await inline_files(llm_request)
    return None
