"""ADK's memory on PostgreSQL: the text of what an agent put in memory, searched by its words."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Optional

from google.adk.events import Event
from google.adk.memory import BaseMemoryService
from google.adk.memory.base_memory_service import SearchMemoryResponse
from google.adk.memory.memory_entry import MemoryEntry
from google.adk.sessions import Session
from google.genai import types
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from aion.db.schema_names import adk_schema, qualified
from aion.adk.server.tables import MEMORY_DELETIONS_TABLE, MEMORY_TABLE

__all__ = ["MAX_SEARCH_RESULTS", "AionADKMemoryService", "text_only"]

MAX_SEARCH_RESULTS = 10
"""How many memories a search answers with at most, the best matches first."""

MAX_QUERY_WORDS = 32
"""How many distinct words of a query a search matches on."""

_WORD = re.compile(r"\w+")


def text_only(content: Optional[types.Content]) -> Optional[types.Content]:
    """``content`` with its text parts alone, or None when it has none.

    A file's bytes, a function call or response and the model's thoughts are
    left out: memory keeps what was said.
    """
    if content is None or not content.parts:
        return None
    parts = [types.Part(text=part.text) for part in content.parts if part.text and not part.thought]
    if not parts:
        return None
    return types.Content(role=content.role, parts=parts)


class AionADKMemoryService(BaseMemoryService):
    """A memory service on the server's database, keyed by agent and memory owner.

    ADK's ``app_name`` and ``user_id`` are the Aion agent id and the
    conversation's memory owner - the Runner reaches the service through
    ``TurnMemoryService``, which names it (``memory_owner``) - so an agent
    finds only what it put in memory for that owner: a private conversation's
    caller in any of their conversations, a gateway conversation in itself
    alone. Nothing is written
    unless the agent writes it - ``add_session_to_memory`` from a callback,
    as ADK has it - and adding a session again adds only its new events.
    Only text is kept (``text_only``); a search matches the words of the
    query, in any language, and answers with the best ``MAX_SEARCH_RESULTS``.
    A memory the agent deletes (``delete_memory``) is not kept again when
    its session is added again.
    """

    def __init__(self, engine: AsyncEngine, schema: Optional[str] = None) -> None:
        """Keep memories through ``engine`` in ``schema``; None for the deployment's ADK schema."""
        self._engine = engine
        schema = schema if schema is not None else adk_schema()
        self._table = qualified(schema, MEMORY_TABLE)
        self._deletions = qualified(schema, MEMORY_DELETIONS_TABLE)

    async def add_session_to_memory(self, session: Session) -> None:
        """Keep the text of every event of ``session`` neither kept yet nor deleted."""
        await self._insert(
            _event_rows(session.app_name, session.user_id, session.id, session.events, None), unless_deleted=True
        )

    async def add_events_to_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        events: Sequence[Event],
        session_id: Optional[str] = None,
        custom_metadata: Optional[Mapping[str, object]] = None,
    ) -> None:
        """Keep the text of ``events`` neither kept yet nor deleted."""
        await self._insert(_event_rows(app_name, user_id, session_id or "", events, custom_metadata), unless_deleted=True)

    async def add_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        memories: Sequence[MemoryEntry],
        custom_metadata: Optional[Mapping[str, object]] = None,
    ) -> None:
        """Keep the text of entries the agent wrote itself, whatever their ids: a deleted one's included."""
        rows = []
        for memory in memories:
            content = text_only(memory.content)
            if content is None:
                continue
            metadata = {**(custom_metadata or {}), **(memory.custom_metadata or {})}
            rows.append(
                _row(app_name, user_id, "", memory.id or uuid.uuid4().hex, memory.author, memory.timestamp, content, metadata)
            )
        await self._insert(rows)

    async def search_memory(self, *, app_name: str, user_id: str, query: str) -> SearchMemoryResponse:
        """The memories of this agent and owner that share the most words with ``query``."""
        words = list(dict.fromkeys(word.lower() for word in _WORD.findall(query)))[:MAX_QUERY_WORDS]
        if not words:
            return SearchMemoryResponse(memories=[])
        params: dict[str, Any] = {f"w{index}": word for index, word in enumerate(words)}
        terms = " || ".join(f"plainto_tsquery('simple', :w{index})" for index in range(len(words)))
        params.update(app_name=app_name, user_id=user_id, limit=MAX_SEARCH_RESULTS)
        statement = text(
            f"SELECT entry_id, author, \"timestamp\", content, custom_metadata FROM {self._table} "
            f"CROSS JOIN (SELECT {terms} AS query) AS q "
            "WHERE app_name = :app_name AND user_id = :user_id AND search @@ q.query "
            "ORDER BY ts_rank(search, q.query) DESC, created_at DESC LIMIT :limit"
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(statement, params)).mappings().all()
        return SearchMemoryResponse(
            memories=[
                MemoryEntry(
                    id=row["entry_id"],
                    author=row["author"],
                    timestamp=row["timestamp"],
                    content=types.Content.model_validate(row["content"]),
                    custom_metadata=row["custom_metadata"] or {},
                )
                for row in rows
            ]
        )

    async def delete_memory(self, *, app_name: str, user_id: str, memory_id: Optional[str] = None) -> None:
        """Forget the memory ``memory_id`` of this agent and owner: the ``MemoryEntry.id`` a search answered with.

        Every row of it goes, in whichever conversation it was kept, and its
        id is kept in ``MEMORY_DELETIONS_TABLE``: adding its session or its
        events again keeps nothing of it, as with ADK's in-memory service,
        so an agent that adds its session after every turn does not bring
        it back. An entry the agent writes itself with ``add_memory`` is kept
        whatever its id. No id deletes nothing.
        """
        if not memory_id:
            return
        params = {"app_name": app_name, "user_id": user_id, "entry_id": memory_id}
        async with self._engine.begin() as conn:
            await conn.execute(
                text(
                    f"INSERT INTO {self._deletions} (app_name, user_id, entry_id) "
                    "VALUES (:app_name, :user_id, :entry_id) ON CONFLICT DO NOTHING"
                ),
                params,
            )
            await conn.execute(
                text(
                    f"DELETE FROM {self._table} "
                    "WHERE app_name = :app_name AND user_id = :user_id AND entry_id = :entry_id"
                ),
                params,
            )

    async def _insert(self, rows: list[dict[str, Any]], *, unless_deleted: bool = False) -> None:
        """Keep ``rows`` not kept yet; with ``unless_deleted``, none whose id the agent deleted for its owner."""
        if not rows:
            return
        columns = '(app_name, user_id, session_id, entry_id, author, "timestamp", content, custom_metadata, text)'
        values = (
            "CAST(:app_name AS text), CAST(:user_id AS text), CAST(:session_id AS text), CAST(:entry_id AS text), "
            "CAST(:author AS text), CAST(:timestamp AS text), CAST(:content AS jsonb), "
            "CAST(:custom_metadata AS jsonb), CAST(:text AS text)"
        )
        if unless_deleted:
            source = (
                f"SELECT {values} WHERE NOT EXISTS (SELECT 1 FROM {self._deletions} AS deleted "
                "WHERE deleted.app_name = CAST(:app_name AS text) AND deleted.user_id = CAST(:user_id AS text) "
                "AND deleted.entry_id = CAST(:entry_id AS text))"
            )
        else:
            source = f"VALUES ({values})"
        statement = text(f"INSERT INTO {self._table} {columns} {source} ON CONFLICT DO NOTHING")
        async with self._engine.begin() as conn:
            await conn.execute(statement, rows)


def _event_rows(
    app_name: str,
    user_id: str,
    session_id: str,
    events: Iterable[Event],
    custom_metadata: Optional[Mapping[str, object]],
) -> list[dict[str, Any]]:
    rows = []
    for event in events:
        content = text_only(event.content)
        if content is None:
            continue
        timestamp = datetime.fromtimestamp(event.timestamp).isoformat() if event.timestamp else None
        rows.append(_row(app_name, user_id, session_id, event.id, event.author, timestamp, content, custom_metadata))
    return rows


def _row(
    app_name: str,
    user_id: str,
    session_id: str,
    entry_id: str,
    author: Optional[str],
    timestamp: Optional[str],
    content: types.Content,
    custom_metadata: Optional[Mapping[str, object]],
) -> dict[str, Any]:
    return {
        "app_name": app_name,
        "user_id": user_id,
        "session_id": session_id,
        "entry_id": entry_id,
        "author": author,
        "timestamp": timestamp,
        "content": content.model_dump_json(exclude_none=True),
        "custom_metadata": json.dumps(dict(custom_metadata or {}), default=str),
        "text": " ".join(part.text for part in content.parts or () if part.text),
    }
