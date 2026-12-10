"""Converts LangChain content blocks to A2A Part objects."""

from __future__ import annotations

import base64
import logging

from a2a.types import Part
from google.protobuf import json_format, struct_pb2
from langchain_core.messages import BaseMessage

from aion.core.a2a.files import STORED_FILE_KEY, StoredFile
from langchain_core.messages.content import ContentBlock  # type: ignore[attr-defined]

logger = logging.getLogger(__name__)

_DATA_BLOCK_TYPES = frozenset({"image", "audio", "video", "file"})
# Every block langchain-core defines for a tool call or its result, streamed or
# whole. A model streaming a tool call sends `tool_call_chunk` blocks; a
# provider-side tool answers with `server_tool_result`. None of it is the
# agent speaking.
_TOOL_BLOCK_TYPES = frozenset({
    "tool_call",
    "tool_call_chunk",
    "invalid_tool_call",
    "server_tool_call",
    "server_tool_call_chunk",
    "server_tool_result",
})


class LcToA2AConverter:
    """Converts LangChain ContentBlock objects to A2A Part objects.

    Tool blocks (calls, their streamed chunks and provider-side results) are
    skipped — they're not surfaced at the A2A level, and so is a text block
    with no text. A model's refusal is text: the words the model answered
    with. Unknown block types fall back to DataPart so nothing is silently
    dropped.

    Not meant to be instantiated — use from_message() or from_block() directly.
    """

    @classmethod
    def from_message(cls, message: BaseMessage, *, include_reasoning: bool = False) -> list[Part]:
        """Convert all content blocks of a message to A2A Parts, skipping tool blocks.

        A refusal the OpenAI Chat Completions API returned is not in the
        content: langchain-openai keeps it in ``additional_kwargs["refusal"]``
        and leaves the content empty. langchain-core 1.9 and later also give
        it as a refusal block of ``content_blocks``. It becomes one text part
        either way, as a refusal block does.
        """
        parts: list[Part] = []
        refused = False
        for block in message.content_blocks:
            refused = refused or _refusal_of(block) is not None
            part = cls.from_block(block, include_reasoning=include_reasoning)
            if part is not None:
                parts.append(part)
        refusal = message.additional_kwargs.get("refusal")
        if not refused and isinstance(refusal, str) and refusal:
            parts.append(Part(text=refusal))
        return parts

    @classmethod
    def from_block(cls, block: ContentBlock, *, include_reasoning: bool = False) -> Part | None:
        """Convert a single ContentBlock to an A2A Part.

        Returns None for tool-related blocks, for a text or refusal block
        with no text, and for reasoning blocks when include_reasoning is
        False (default).
        """
        block_type: str = block.get("type", "")

        if block_type in _TOOL_BLOCK_TYPES:
            return None

        if block_type == "reasoning":
            return cls._from_reasoning(block) if include_reasoning else None

        if block_type == "text":
            return cls._from_text(block)
        if block_type in _DATA_BLOCK_TYPES:
            return cls._from_data_content(block)

        refusal = _refusal_of(block)
        if refusal is not None:
            return Part(text=refusal) if refusal else None

        logger.debug("Unhandled ContentBlock type %r – wrapping as DataPart", block_type)
        return cls._fallback(block)

    @staticmethod
    def _from_text(block: ContentBlock) -> Part | None:
        """A text block's text; a block with no text has nothing to show.

        The OpenAI Responses API marks where a text output ends, and where a
        new phase of the output starts, with a block whose text is empty.
        """
        text = block.get("text", "")
        return Part(text=text) if text else None

    @staticmethod
    def _from_reasoning(block: ContentBlock) -> Part:
        """Reasoning blocks are surfaced as plain text with metadata marking their origin."""
        return Part(
            text=block.get("reasoning", ""),
            metadata={
                "lc_block_type": "reasoning",
                "lc_block_id": block.get("id", ""),
            },
        )

    @classmethod
    def _from_data_content(cls, block: ContentBlock) -> Part:
        """Handle image / audio / video / file blocks by where their content is.

        ``message.content_blocks`` yields langchain's standard blocks, which
        name the content by key: inline ``base64``, a ``url``, or a provider
        ``file_id``. A block built by hand may still use the legacy
        ``source_type`` form, which is read when present. Inline content
        becomes ``Part(raw=...)``, which the server stores and replaces with a
        URL like any other outbound file; the block's ``filename``, at the top
        level or in ``extras``, names the file. A block that links to a stored
        file keeps the reference to it (``aion:file`` in ``extras``) on the
        part, so its link can be issued again.
        """
        mime_type: str | None = block.get("mime_type")
        filename: str | None = block.get("filename") or (block.get("extras") or {}).get("filename")

        if "source_type" in block:
            return cls._from_legacy_data_content(block, mime_type, filename)

        if block.get("base64"):
            return Part(
                raw=base64.b64decode(block["base64"]),
                media_type=mime_type or "application/octet-stream",
                filename=filename,
            )

        if block.get("url"):
            part = Part(url=block["url"], media_type=mime_type, filename=filename)
            stored = StoredFile.from_metadata((block.get("extras") or {}).get(STORED_FILE_KEY))
            if stored is not None:
                stored.write_to(part)
            return part

        if block.get("file_id"):
            return Part(url=block["file_id"], media_type=mime_type, filename=filename)

        logger.warning("Block type %r carries no base64, url or file_id", block.get("type"))
        return cls._fallback(block)

    @classmethod
    def _from_legacy_data_content(
        cls, block: ContentBlock, mime_type: str | None, filename: str | None
    ) -> Part:
        """Handle a data block in the legacy form, dispatching by ``source_type``."""
        source_type: str = block.get("source_type", "")

        if source_type == "url":
            return Part(url=block.get("url", ""), media_type=mime_type, filename=filename)

        if source_type == "base64":
            raw_bytes = base64.b64decode(block.get("data", ""))
            return Part(
                raw=raw_bytes,
                media_type=mime_type or "application/octet-stream",
                filename=filename,
            )

        if source_type == "id":
            return Part(url=block.get("id", ""), media_type=mime_type, filename=filename)

        if source_type == "plain_text":
            return Part(text=block.get("text", ""))

        logger.warning(
            "Unknown source_type %r in block type %r",
            source_type,
            block.get("type"),
        )
        return cls._fallback(block)

    @staticmethod
    def _fallback(block: ContentBlock) -> Part:
        """Wrap an unknown block verbatim as a data Part."""
        proto_value = struct_pb2.Value()
        json_format.ParseDict(dict(block), proto_value)
        return Part(
            data=proto_value,
            metadata={"lc_block_type": block.get("type", "unknown")},
        )


def _refusal_of(block: ContentBlock) -> str | None:
    """The text of a model's refusal block, or None when ``block`` is not one.

    The OpenAI Responses API answers a request it refuses with a ``refusal``
    content block. ``content_blocks`` gives it as a ``refusal`` block in
    langchain-core 1.9 and later, and wraps it as ``non_standard`` before.
    """
    if block.get("type") == "non_standard":
        value = block.get("value")
        block = value if isinstance(value, dict) else {}
    if block.get("type") != "refusal":
        return None
    refusal = block.get("refusal")
    return refusal if isinstance(refusal, str) else ""
