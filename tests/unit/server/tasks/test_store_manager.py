"""Tests that the store manager picks a2a-sdk's cluster or single-process mode."""

from unittest.mock import Mock, patch

import pytest

from aion.server.tasks.context_artifacts import InMemoryContextArtifacts, PostgresContextArtifacts
from aion.server.tasks.event_stream import PostgresTaskEventStream
from aion.server.tasks.store_manager import StoreManager
from aion.server.tasks.stores.in_memory_task_store import InMemoryTaskStore
from aion.server.tasks.stores.postgres_task_store import PostgresTaskStore
from aion.server.tasks.stores.postgres_versioned_task_store import PostgresVersionedTaskStore
from aion.server.tasks.turns import ConversationTurns


def test_without_a_database_the_handler_gets_the_plain_in_memory_store() -> None:
    """Single-process mode: no versions and no event stream, as in a2a-sdk."""
    manager = StoreManager()

    with patch("aion.server.tasks.store_manager.db_manager", Mock(is_initialized=False)):
        manager.initialize("test-agent")

    assert isinstance(manager.get_store(), InMemoryTaskStore)
    assert manager.get_handler_store() is manager.get_store()
    assert manager.get_event_stream() is None
    assert isinstance(manager.get_context_artifacts(), InMemoryContextArtifacts)


def test_with_a_database_the_handler_gets_the_versioned_store_and_the_stream() -> None:
    """Cluster mode: a versioned store over the Postgres store, and a2a-sdk's stream woken by PostgreSQL."""
    manager = StoreManager()
    db_manager = Mock(is_initialized=True)

    with patch("aion.server.tasks.store_manager.db_manager", db_manager):
        manager.initialize("test-agent")

    handler_store = manager.get_handler_store()
    assert isinstance(manager.get_store(), PostgresTaskStore)
    assert isinstance(handler_store, PostgresVersionedTaskStore)
    assert handler_store.as_task_store is manager.get_store()
    stream = manager.get_event_stream()
    assert isinstance(stream, PostgresTaskEventStream)
    assert stream._engine is db_manager.get_engine.return_value
    assert stream._create_table is False
    assert stream.listener._dsn is db_manager.get_dsn
    assert isinstance(manager.get_context_artifacts(), PostgresContextArtifacts)


def test_the_turns_of_conversations_are_kept_beside_the_reservations() -> None:
    """One instance for the server, over the reservations admission keeps, on either store."""
    for initialized in (False, True):
        manager = StoreManager()
        with patch("aion.server.tasks.store_manager.db_manager", Mock(is_initialized=initialized)):
            manager.initialize("test-agent")

        turns = manager.get_conversation_turns()

        assert isinstance(turns, ConversationTurns)
        assert turns._admission is manager.get_admission()
        assert manager.get_conversation_turns() is turns


def test_the_turns_of_conversations_are_refused_before_initialization() -> None:
    with pytest.raises(RuntimeError):
        StoreManager().get_conversation_turns()
