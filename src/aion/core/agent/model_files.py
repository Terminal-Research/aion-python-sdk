"""Reading a file of the conversation to put it into a model request.

A stored file reaches an agent as an address. A model provider cannot be
relied on to fetch it: the address is that of the deployment's own storage -
one that works only with its authorization, or a download link with a limited
lifetime - and several model APIs take a file only by its content. So the SDK's
model helpers send every file by its content, and read it here: from what the
turn read or stored already (``aion.core.a2a.file_contents``), otherwise from
storage through the turn's conversation. For a protected Aion Files URL,
the conversation requests the content with the runtime's credentials and
the turn's signed attribution when available.

File preparation raises before sending the model request. The developer
receives file identifiers and service diagnostics. Unhandled file errors fail
the A2A task with a caller-safe reason.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlsplit

from a2a.types import Part

from aion.core.a2a.file_contents import content_key, file_contents
from aion.core.a2a.files import StoredFile
from aion.core.exceptions import (
    ConversationFileError,
    ConversationFileForbiddenError,
    ConversationFileRemovedError,
    ConversationFileTooLargeError,
    ConversationUnavailableError,
    FileErrorDetails,
    ModelFileError,
    ModelFileForbiddenError,
    ModelFileRemovedError,
    ModelFileTooLargeError,
)
from aion.core.settings import file_settings

logger = logging.getLogger(__name__)

__all__ = [
    "HeldDocuments",
    "ModelFileForbiddenError",
    "ModelFileRemovedError",
    "ModelFileTooLargeError",
    "holding_documents",
    "on_turn_event_loop",
    "place_held_documents",
    "read_file_for_model",
    "read_file_for_model_sync",
    "stored_file_at",
    "stored_file_holding",
]

SYNC_READ_TIMEOUT_SECONDS = 120.0
"""How long a worker thread waits for the turn's event loop to read a file."""


def _details(
        key: str, stored: StoredFile | None, error: ConversationFileError | None = None,
) -> tuple[FileErrorDetails, str | None]:
    """Return the service diagnostics and media type resolved by the conversation or cached in the turn."""
    details = file_contents().failure_details(key)
    media_type = details.pop("media_type", None)
    if stored is not None:
        details.update(file_id=stored.file_id, version_id=stored.version_id)
    if error is not None:
        media_type = getattr(error, "media_type", None) or media_type
        details.update(
            file_id=error.file_id or details.get("file_id"),
            version_id=error.version_id or details.get("version_id"),
            status_code=error.status_code,
            code=error.code,
        )
    return details, media_type


def _too_large(
        key: str, label: str, limit: int, stored: StoredFile | None,
        media_type: str | None, cause: ConversationFileError | None = None,
) -> ModelFileTooLargeError:
    details, resolved_type = _details(key, stored, cause)
    reported_limit = None if details.get("status_code") == 413 else limit
    error = ModelFileTooLargeError(label, reported_limit, media_type=media_type or resolved_type, **details)
    if file_contents().mark_too_large(key, {**details, "media_type": resolved_type or media_type}):
        logger.warning("%s", error)
    return error


def _removed(
        key: str, label: str, stored: StoredFile | None,
        media_type: str | None, cause: ConversationFileError | None = None,
) -> ModelFileRemovedError:
    details, resolved_type = _details(key, stored, cause)
    error = ModelFileRemovedError(label, media_type=media_type or resolved_type, **details)
    if file_contents().mark_removed(key, {**details, "media_type": resolved_type or media_type}):
        logger.warning("%s", error)
    return error


def _known_too_large(key: str, limit: int, stored: Optional[StoredFile]) -> bool:
    """Whether the file is too large for a model request by what is known without reading it."""
    if stored is not None and stored.byte_size is not None and stored.byte_size > limit:
        return True
    return file_contents().is_too_large(key)


async def read_file_for_model(
        url: str,
        *,
        name: Optional[str] = None,
        stored: Optional[StoredFile] = None,
        media_type: Optional[str] = None,
) -> bytes:
    """The bytes of the file at ``url``, to send to a model in place of the address.

    Args:
        url: The address a file part of the conversation holds.
        name: The file's name, for the reason given when it cannot be sent.
        stored: The stored file the address links to, when the place that
            holds the address keeps it too - a framework's state does
            (``aion.server.files.turn``). The conversation reads the file
            using this reference when supplied. Otherwise it looks up the
            address in the conversation.
        media_type: The file's media type, kept with the content the turn
            reads, so that the same bytes in a later request of the turn lead
            back to the stored file (``stored_file_holding``).

    Raises:
        ModelFileTooLargeError: The file is larger than a model request may
            carry: by the size its reference records, or by a read in this
            turn.
        ModelFileForbiddenError: The storage service does not make the
            stored file available to the reader.
        ModelFileRemovedError: The stored file is no longer stored.
        ModelFileError: The file could not be read.
    """
    from aion.core.runtime.context.conversation import current_conversation, fetch_file

    limit = file_settings.model_file_max_bytes
    label = name or "file"
    part = _stored_part(url, name, stored, media_type)
    key = content_key(part) if part is not None else f"url:{url}"
    if file_contents().is_removed(key):
        raise _removed(key, label, stored, media_type)
    if _known_too_large(key, limit, stored):
        raise _too_large(key, label, limit, stored, media_type)
    try:
        try:
            conversation = current_conversation()
        except ConversationUnavailableError:
            # Outside a turn there is no conversation to renew a link through:
            # the address is read as it is.
            async def download() -> bytes:
                return await fetch_file(url, label=label, max_bytes=limit)

            content = await file_contents().load(key, download, url=url)
        else:
            if part is not None:
                content = await conversation.read_file(part, max_bytes=limit)
            else:
                content = await conversation.read_file_at(url, name=name, max_bytes=limit)
    except ConversationFileTooLargeError as error:
        raise _too_large(key, label, limit, stored, media_type, error) from error
    except ConversationFileForbiddenError as error:
        details, resolved_type = _details(key, stored, error)
        raise ModelFileForbiddenError(label, media_type=media_type or resolved_type, **details) from error
    except ConversationFileRemovedError as error:
        raise _removed(key, label, stored, media_type, error) from error
    except ConversationFileError as error:
        details, resolved_type = _details(key, stored, error)
        media_type = media_type or resolved_type
        if error.status_code in (401, 403):
            raise ModelFileForbiddenError(label, media_type=media_type, **details) from error
        if error.status_code == 413:
            raise _too_large(key, label, limit, stored, media_type, error) from error
        if error.status_code in (404, 410):
            raise _removed(key, label, stored, media_type, error) from error
        raise ModelFileError(f"{error} It could not be sent to the model.",
                             label=label, media_type=media_type, **details) from error
    if len(content) > limit:
        raise _too_large(key, label, limit, stored, media_type)
    return content


def _stored_part(
        url: str, name: Optional[str], stored: Optional[StoredFile], media_type: Optional[str] = None
) -> Optional[Part]:
    """The part a stored file is read by: its address, its name, its media type and the reference to it."""
    if stored is None:
        return None
    part = Part(url=url, filename=name or "", media_type=media_type or "")
    stored.write_to(part)
    return part


def read_file_for_model_sync(
        url: str,
        *,
        name: Optional[str] = None,
        stored: Optional[StoredFile] = None,
        media_type: Optional[str] = None,
) -> bytes:
    """``read_file_for_model`` for code that cannot ``await``: a model called with ``invoke``.

    A framework runs such code in a worker thread while the turn's event loop
    goes on. The read is handed to that loop and waited for here, so it is the
    same read ``read_file_for_model`` makes: from memory, or through the
    turn's conversation, whatever became of the link. Code on another event
    loop hands the read to the turn's loop the same way.

    Called on the turn's event loop itself - ``invoke`` inside a coroutine -
    the read cannot be handed anywhere: the loop would wait for itself. A
    stored file's address works only with authorization, and a download on
    the loop would hold every turn of the process, so nothing is read, not
    even from memory: the task fails at once with a reason that says to
    ``await`` the model instead. The same call fails on the first turn with a
    file, not only once a file of an earlier turn is no longer in memory.
    Outside a turn the file comes from memory or is fetched from its address
    as it is.

    Raises:
        ModelFileTooLargeError: As ``read_file_for_model``.
        ModelFileForbiddenError: As ``read_file_for_model``, when the file is
            read through the turn's conversation.
        ModelFileRemovedError: As ``read_file_for_model``.
        ModelFileError: As ``read_file_for_model``, and on the turn's event
            loop.
    """
    from aion.core.runtime.context.conversation import current_conversation

    label = name or "file"
    details: FileErrorDetails = {"file_id": stored.file_id, "version_id": stored.version_id} if stored else {}
    if on_turn_event_loop():
        raise ModelFileError(
            f"File {label!r} could not be read: a model called without await, with invoke() or stream(), "
            "runs on the turn's event loop and cannot read it there. Call ainvoke() or astream() in an async "
            "node, or call the model from a synchronous node. It could not be sent to the model.",
            label=label, media_type=media_type, **details,
        )
    try:
        loop = current_conversation().loop
    except ConversationUnavailableError:
        loop = None
    if loop is not None and loop.is_running():
        reading = asyncio.run_coroutine_threadsafe(
            read_file_for_model(url, name=name, stored=stored, media_type=media_type), loop
        )
        try:
            return reading.result(timeout=SYNC_READ_TIMEOUT_SECONDS)
        except concurrent.futures.TimeoutError as error:
            reading.cancel()
            raise ModelFileError(
                f"File {label!r} could not be read in time. It could not be sent to the model.",
                label=label, media_type=media_type, **details,
            ) from error
    return _read_from_address(url, name=name, stored=stored, media_type=media_type)


def on_turn_event_loop() -> bool:
    """Whether the code runs on the event loop of the turn in progress.

    Code there cannot wait for anything the turn's loop would do, the read of
    a stored file included, and what it does without ``await`` holds every
    turn the loop serves. False outside a turn, in a worker thread, and on
    another event loop.
    """
    from aion.core.runtime.context.conversation import current_conversation

    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        return False
    try:
        return current_conversation().loop is running
    except ConversationUnavailableError:
        return False


def stored_file_at(url: str) -> Optional[StoredFile]:
    """The stored reference the turn associated with this address."""
    return file_contents().stored_file_at(url)


def stored_file_holding(content: bytes, media_type: Optional[str]) -> Optional[StoredFile]:
    """The unique stored file matching the bytes and media type in this turn."""
    found = file_contents().stored_file_with(content, media_type=media_type or "")
    return found[1] if found is not None else None


def _read_from_address(
        url: str, *, name: Optional[str], stored: Optional[StoredFile] = None, media_type: Optional[str] = None
) -> bytes:
    """The file from memory, or fetched from its address as it is, without ``await``.

    Only public addresses are fetched, as by ``fetch_file``.
    """
    import httpx

    from aion.core.http import file_transport
    from aion.core.runtime.context.conversation import FILE_READ_TIMEOUT_SECONDS, MAX_FILE_REDIRECTS

    limit = file_settings.model_file_max_bytes
    label = name or "file"
    contents = file_contents()
    part = _stored_part(url, name, stored, media_type)
    key = content_key(part) if part is not None else f"url:{url}"
    if contents.is_removed(key):
        raise _removed(key, label, stored, media_type)
    if _known_too_large(key, limit, stored):
        raise _too_large(key, label, limit, stored, media_type)
    content = contents.get_by_url(url)
    if content is None and part is not None:
        content = contents.get(key)
    if content is None:
        chunks: list[bytes] = []
        size = 0
        details, _ = _details(key, stored)
        try:
            with httpx.Client(
                    transport=file_transport.file_transport(),
                    trust_env=False,
                    timeout=FILE_READ_TIMEOUT_SECONDS,
                    follow_redirects=True,
                    max_redirects=MAX_FILE_REDIRECTS,
            ) as client:
                with client.stream("GET", url) as response:
                    if response.status_code >= 400:
                        status = response.status_code
                        details["status_code"] = status
                        if status in (401, 403):
                            raise ModelFileForbiddenError(label, media_type=media_type, **details)
                        if status == 413:
                            cause = ConversationFileTooLargeError(label, None, **details)
                            raise _too_large(key, label, limit, stored, media_type, cause) from cause
                        if status in (404, 410):
                            cause = ConversationFileRemovedError(label, media_type, **details)
                            raise _removed(key, label, stored, media_type, cause) from cause
                        raise ModelFileError(f"File {label!r} could not be read (HTTP {status}).",
                                             label=label, media_type=media_type, **details)
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > limit:
                            break
                        chunks.append(chunk)
        except file_transport.AddressNotPublicError as error:
            raise ModelFileError(
                f"File {label!r} could not be read: its address is not a public one, and files "
                "are downloaded from public addresses only. It could not be sent to the model.",
                label=label, media_type=media_type, **details,
            ) from error
        except httpx.HTTPError as error:
            raise ModelFileError(
                f"File {label!r} could not be read: {type(error).__name__}. It could not be sent to the model.",
                label=label, media_type=media_type, **details,
            ) from error
        if size <= limit:
            content = b"".join(chunks)
            logger.debug("Downloaded file %r (%d bytes) from %s", label, size, urlsplit(url).hostname)
            contents.put(key, content, url=url, stored=stored, media_type=media_type)
    if content is None or len(content) > limit:
        raise _too_large(key, label, limit, stored, media_type)
    return content


# -- a document in an OpenAI-format request ---------------------------------

@dataclass
class HeldDocuments:
    """The documents of one model request, held until the request is built.

    A model class that would send a document its own way - ADK's ``LiteLlm``
    uploads one to the provider's Files API when the model is OpenAI's - is
    given a short text mark in its place (``hold``). The client that sends
    the finished request swaps each mark for the document, in the request's
    body (``place``), so the document travels the way the SDK decides: once,
    with the request, and nothing is left at the provider.
    """

    _documents: dict[str, tuple[bytes, str, Optional[str]]] = field(default_factory=dict)

    def hold(self, content: bytes, *, mime_type: str, name: Optional[str] = None) -> str:
        """Keep a document and return the text mark that stands for it."""
        mark = f"[aion-file:{uuid.uuid4().hex}]"
        self._documents[mark] = (content, mime_type, name)
        return mark

    def place(self, messages: list[Any]) -> list[Any]:
        """The messages of a Chat Completions request with every mark replaced by its document.

        A document becomes a ``file`` content part carrying the file's name
        and its content as a data URL, in the user message its mark is in.

        Raises:
            ModelFileError: A held document's mark is in no user message, so
                the request would go out without the file.
        """
        if not self._documents:
            return messages
        placed: set[str] = set()
        result = [self._place_in(message, placed) for message in messages]
        for mark, (_, media_type, name) in self._documents.items():
            if mark not in placed:
                label = name or "file"
                raise ModelFileError(
                    f"File {label!r} could not be put into the model request.", label=label, media_type=media_type,
                )
        return result

    def _place_in(self, message: Any, placed: set[str]) -> Any:
        if not isinstance(message, dict) or message.get("role") != "user":
            return message
        content = message.get("content")
        parts = [{"type": "text", "text": content}] if isinstance(content, str) else content
        if not isinstance(parts, list) or not any(self._marks_in(part) for part in parts):
            return message
        replaced: list[Any] = []
        for part in parts:
            marks = self._marks_in(part)
            if not marks:
                replaced.append(part)
                continue
            rest = part["text"]
            for mark in marks:
                before, _, rest = rest.partition(mark)
                if before.strip():
                    replaced.append({"type": "text", "text": before})
                replaced.append(self._file_part(mark))
                placed.add(mark)
            if rest.strip():
                replaced.append({"type": "text", "text": rest})
        return {**message, "content": replaced}

    def _marks_in(self, part: Any) -> list[str]:
        """The marks a text part holds, in the order they appear."""
        if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
            return []
        text = part["text"]
        return sorted((mark for mark in self._documents if mark in text), key=text.index)

    def _file_part(self, mark: str) -> dict[str, Any]:
        content, mime_type, name = self._documents[mark]
        data = base64.b64encode(content).decode()
        return {"type": "file", "file": {"filename": name or "file", "file_data": f"data:{mime_type};base64,{data}"}}


_held_documents: ContextVar[Optional[HeldDocuments]] = ContextVar("aion_held_documents", default=None)


@contextmanager
def holding_documents(held: Optional[HeldDocuments] = None) -> Iterator[HeldDocuments]:
    """Hold the documents of the model request made inside the block: ``held``, or none yet."""
    held = held if held is not None else HeldDocuments()
    token = _held_documents.set(held)
    try:
        yield held
    finally:
        _held_documents.reset(token)


def place_held_documents(messages: list[Any]) -> list[Any]:
    """Put the documents held for the request being sent into its messages; see ``HeldDocuments``."""
    held = _held_documents.get()
    return held.place(messages) if held is not None else messages
