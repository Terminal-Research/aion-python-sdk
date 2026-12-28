"""The server's store on PostgreSQL: LangGraph's store tables in the LangGraph schema, each user's data apart.

The database is migrated as ``aion db migrate`` does it, and a real graph
uses ``runtime.store`` in turns of several users and agents. Every agent id
holds the test's own run id, which finds and removes its rows.
"""

from __future__ import annotations

import uuid
from typing import Any, TypedDict

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from psycopg import sql

from aion.db.postgres.constants import AION_SCHEMA, LANGGRAPH_SCHEMA
from aion.db.postgres.migrations import SchemaState
from aion.langgraph.server.store import StoreFactory
from aion.langgraph.server.store.postgres import AionAsyncPostgresStore, check_store_tables, migrate_store_tables
from aion.server.agent.adapters import StateScope
from tests.integration.server.tasks.postgres_support import POSTGRES_TEST_URL, prepared_database

pytestmark = pytest.mark.skipif(not POSTGRES_TEST_URL, reason="POSTGRES_TEST_URL is not set")

ALICE = "aion:v1:User:alice"
BOB = "aion:v1:User:bob"


class State(TypedDict, total=False):
    found: Any


@pytest.fixture
async def db():
    async with prepared_database() as manager:
        yield manager


def _graph(node, store):
    builder = StateGraph(State)
    builder.add_node("node", node)
    builder.add_edge(START, "node")
    builder.add_edge("node", END)
    return builder.compile(checkpointer=InMemorySaver(), store=store)


async def _turn(graph, agent: str, owner: str, context: str = "ctx-1") -> Any:
    thread_id = StateScope(agent_id=agent, owner_scope=owner).key_for(context)
    return ((await graph.ainvoke({}, {"configurable": {"thread_id": thread_id}})) or {}).get("found")


async def _remember(state, runtime: Runtime):
    await runtime.store.aput(("memories",), "language", {"value": "Russian"})
    return {}


def _recall(state, runtime: Runtime):
    """Synchronous, as a node may be: the store answers it from the server's event loop."""
    item = runtime.store.get(("memories",), "language")
    return {"found": None if item is None else item.value}


def _remember_as(writer: str):
    async def remember(state, runtime: Runtime):
        await runtime.store.aput(("memories",), "language", {"writer": writer})
        return {}

    return remember


async def _look(state, runtime: Runtime):
    return {"found": {
        "search": [(item.namespace, item.value) for item in await runtime.store.asearch(())],
        "namespaces": await runtime.store.alist_namespaces(),
    }}


async def _rows(db, pattern: str) -> list[tuple[str, Any]]:
    async with db.get_pool().connection() as conn:
        cursor = await conn.execute(
            sql.SQL("SELECT prefix, value FROM {}.store WHERE prefix LIKE %s ORDER BY prefix").format(
                sql.Identifier(LANGGRAPH_SCHEMA)
            ),
            (pattern,),
        )
        return await cursor.fetchall()


async def _forget_run(db, run: str) -> None:
    async with db.get_pool().connection() as conn:
        await conn.execute(
            sql.SQL("DELETE FROM {}.store WHERE prefix LIKE %s").format(sql.Identifier(LANGGRAPH_SCHEMA)),
            (f"%{run}%",),
        )


async def test_the_store_tables_are_migrated_with_the_database(db) -> None:
    check = await check_store_tables(db)

    assert check.state is SchemaState.CURRENT


async def test_repeating_store_setup_preserves_existing_memory(db) -> None:
    run = uuid.uuid4().hex[:8]
    store = await StoreFactory.create(db_manager=db)
    try:
        await _turn(_graph(_remember, store), run, ALICE)

        # Two servers can both see pending migrations before either takes
        # the setup lock. The second must read the version the first wrote
        # on a pooled connection. Repeat setup here without a timing race.
        await migrate_store_tables(db)

        assert await _turn(_graph(_recall, store), run, ALICE, context="ctx-2") == {"value": "Russian"}
    finally:
        await _forget_run(db, run)


async def test_each_users_memory_lies_apart_in_the_langgraph_schema(db) -> None:
    run = uuid.uuid4().hex[:8]
    agent = f"agent.{run}"
    store = await StoreFactory.create(db_manager=db)
    assert isinstance(store.store, AionAsyncPostgresStore)
    try:
        await _turn(_graph(_remember, store), agent, ALICE, context="ctx-1")

        assert await _turn(_graph(_recall, store), agent, ALICE, context="ctx-2") == {"value": "Russian"}
        assert await _turn(_graph(_recall, store), agent, BOB) is None

        rows = await _rows(db, f"%{run}%")
        async with db.get_pool().connection() as conn:
            search_path = (await (await conn.execute("SHOW search_path")).fetchone())[0]
        assert [(prefix.split(".")[2], value) for prefix, value in rows] == [("memories", {"value": "Russian"})]
        assert search_path == AION_SCHEMA
    finally:
        await _forget_run(db, run)


async def test_a_search_finds_nothing_of_owners_and_agents_whose_names_a_prefix_pattern_also_matches(db) -> None:
    """``bob`` is the start of ``bobby``, and ``_`` in ``LIKE`` stands for any character, ``-`` included.

    langgraph-checkpoint-postgres before 3.2 finds the data under a namespace
    prefix with ``prefix LIKE '<prefix>%'``, unescaped and with no label
    boundary; that pattern, built from the labels of the turn's own row,
    matches that row only. The installed store's search and namespace
    listing return the turn's own data only as well.
    """
    run = uuid.uuid4().hex[:8]
    agent, other_agent = f"my_agent-{run}", f"my-agent-{run}"
    bobby = f"{BOB}by"
    store = await StoreFactory.create(db_manager=db)
    try:
        writers = [(agent, BOB, "bob"), (agent, bobby, "bobby"), (other_agent, BOB, "other agent")]
        for writer_agent, owner, writer in writers:
            await _turn(_graph(_remember_as(writer), store), writer_agent, owner)

        found = await _turn(_graph(_look, store), agent, BOB)

        assert found == {"search": [(("memories",), {"writer": "bob"})], "namespaces": [("memories",)]}
        rows = await _rows(db, f"%{run}%")
        assert len(rows) == 3
        [own] = [prefix for prefix, value in rows if value == {"writer": "bob"}]
        agent_label, owner_label, _ = own.split(".")
        assert [prefix for prefix, _ in await _rows(db, f"{agent_label}.{owner_label}%")] == [own]
    finally:
        await _forget_run(db, run)
