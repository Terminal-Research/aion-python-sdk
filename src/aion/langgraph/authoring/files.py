"""Sending the files of a conversation to a model by their content.

A file the server stored reaches a graph as a content block with the file's
address. The address is that of the deployment's storage - one that works
only with its authorization, or a download link with a limited lifetime -
and a model provider cannot be relied on to fetch it; OpenAI's Chat
Completions takes no file by address at all. ``inline_files``
replaces every such block with the same block carrying the file's content,
right before a model request. The graph's state keeps the address: the
content is put into the request only, never into a checkpoint. A block of a
stored file names it in ``extras`` under ``aion:file``. The conversation uses
that reference to read the file. For protected Aion Files URLs it requests
the content directly. The model receives the bytes and no storage reference.

The models ``aion_chat_openai`` and ``aion_chat_model`` build do this on every
call. A graph that builds its own model calls ``inline_files`` on the
messages it sends:

    from aion.langgraph.authoring import inline_files

    async def answer(state):
        return {"messages": [await model.ainvoke(await inline_files(state["messages"]))]}

Only the model's answer goes back into the state. The messages ``inline_files``
returns keep the ids of the ones they copy, so returning them replaces the
messages of the state with copies that carry the files' content. The
server's checkpointer then links each such file to the stored file the turn
read it from, and stores it only when it cannot tell which one that is.

File preparation raises before the model call when an attachment cannot be
read. The application decides how to handle the error.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Sequence
from typing import Any, Optional

from aion.api._audio import chat_audio_format
from aion.core.a2a.files import STORED_FILE_KEY, StoredFile
from aion.core.agent.model_files import read_file_for_model, read_file_for_model_sync
from langchain_core.messages import BaseMessage

__all__ = ["inline_files", "inline_files_sync"]

FILE_BLOCK_TYPES = frozenset({"image", "audio", "video", "file"})
"""The LangChain content blocks that carry a file."""

OPENAI_FILE_BLOCK_TYPES = frozenset({"image_url", "input_audio"})
"""The content blocks in OpenAI's own format that carry a file."""

def _address(block: Any) -> Optional[str]:
    """The address of a file block that carries no content yet, or None."""
    if not isinstance(block, dict) or block.get("type") not in FILE_BLOCK_TYPES:
        return None
    url = block.get("url")
    if not isinstance(url, str) or "base64" in block or "file_id" in block:
        return None
    return url if url.startswith(("http://", "https://")) else None


def _name(block: dict) -> Optional[str]:
    extras = block.get("extras")
    return extras.get("filename") if isinstance(extras, dict) else None


def _stored(block: dict) -> Optional[StoredFile]:
    """The stored file a block links to, when it names one."""
    extras = block.get("extras")
    return StoredFile.from_metadata(extras.get(STORED_FILE_KEY)) if isinstance(extras, dict) else None


def _with_content(block: dict, content: bytes) -> dict:
    """The block with the file's content in place of its address and of the stored file's name."""
    inlined = {key: value for key, value in block.items() if key != "url"}
    extras = inlined.get("extras")
    if isinstance(extras, dict) and STORED_FILE_KEY in extras:
        extras = {key: value for key, value in extras.items() if key != STORED_FILE_KEY}
        if extras:
            inlined["extras"] = extras
        else:
            del inlined["extras"]
    inlined["base64"] = base64.b64encode(content).decode()
    return inlined


def _addresses(messages: Sequence[BaseMessage]) -> dict[str, tuple[Optional[str], Optional[StoredFile], Optional[str]]]:
    """The addresses of the files to read, each with the file's name, stored file and media type."""
    addresses: dict[str, tuple[Optional[str], Optional[StoredFile], Optional[str]]] = {}
    for message in messages:
        if isinstance(message.content, list):
            for block in message.content:
                url = _address(block)
                if url is not None:
                    mime_type = block.get("mime_type")
                    addresses.setdefault(url, (_name(block), _stored(block), mime_type if isinstance(mime_type, str) else None))
    return addresses


def _assembled(messages: Sequence[BaseMessage], read: dict[str, bytes]) -> list[BaseMessage]:
    result = []
    for message in messages:
        if not isinstance(message.content, list):
            result.append(message)
            continue
        blocks = []
        for block in message.content:
            url = _address(block)
            if url is not None:
                block = _with_content(block, read[url])
            if isinstance(block, dict) and block.get("type") == "audio":
                mime = block.get("mime_type")
                if isinstance(mime, str) and mime.lower().startswith("audio/"):
                    canonical = "audio/" + chat_audio_format(mime)
                    if canonical != mime:
                        block = {**block, "mime_type": canonical}
            blocks.append(block)
        if any(new is not old for new, old in zip(blocks, message.content)):
            message = message.model_copy(update={"content": blocks})
        result.append(message)
    return result


async def inline_files(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    """Copy outgoing messages with stored files inlined and audio formats normalized.

    Raises:
        TaskFailedError: An attachment could not be prepared for this call.
    """
    addresses = _addresses(messages)
    reads = [
        asyncio.create_task(read_file_for_model(url, name=name, stored=stored, media_type=mime))
        for url, (name, stored, mime) in addresses.items()
    ]
    try:
        read = dict(zip(addresses, await asyncio.gather(*reads)))
    except BaseException:
        for task in reads:
            task.cancel()
        await asyncio.gather(*reads, return_exceptions=True)
        raise
    return _assembled(messages, read)


def inline_files_sync(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    """Prepare messages from a sync node. Use inline_files on the turn's event loop.

    Raises:
        TaskFailedError: An attachment could not be read from this context.
    """
    read = {
        url: read_file_for_model_sync(url, name=name, stored=stored, media_type=mime)
        for url, (name, stored, mime) in _addresses(messages).items()
    }
    return _assembled(messages, read)
