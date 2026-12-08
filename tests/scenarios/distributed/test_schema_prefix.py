"""Two servers of a deployment with a schema prefix, started together over one database.

``POSTGRES_SCHEMA_PREFIX`` puts the deployment's tables in schemas of its own.
Both servers start at the same moment, so both migrate those schemas at once
and take turns under each schema's lock; then a conversation paused on one
server is resumed on the other, from the task and the framework state stored
in the prefixed schemas - and nothing of it in the schemas without a prefix.
"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import AsyncIterator, Iterator

import psycopg
import pytest
import pytest_asyncio
from a2a.types import TaskState
from psycopg import sql

from aion.db.schema_names import qualified, schema_names

from tests.scenarios.commands import ask_answer_text
from tests.scenarios.frameworks import Framework
from tests.scenarios.harness import ScenarioClient, ServeProcess, ServeVariant, final_task, reply_texts
from tests.scenarios.harness.pg import postgres_env, postgres_url

from .conftest import HOST_A, HOST_B

pytestmark = [pytest.mark.distributed]

PREFIX = f"Scenario-{uuid.uuid4().hex[:8]}"
"""Mixed case and a hyphen: the schema names are quoted wherever the SDK writes them."""

ANSWER = "use Python"


def _variant(host_name: str) -> ServeVariant:
    return ServeVariant(
        name="default",
        env={**postgres_env(), "HOST_NAME": host_name, "POSTGRES_SCHEMA_PREFIX": PREFIX},
    )


def _drop_schemas() -> None:
    with psycopg.connect(postgres_url(), autocommit=True) as connection:
        for schema in schema_names(PREFIX).all():
            connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture(scope="module")
def prefixed_servers(framework: Framework) -> Iterator[tuple[ServeProcess, ServeProcess]]:
    """Two servers of the prefixed deployment, started at the same time on schemas that do not exist yet."""
    processes = [ServeProcess(framework, _variant(host)) for host in (HOST_A, HOST_B)]
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            started = list(pool.map(ServeProcess.start, processes))
        yield started[0], started[1]
    finally:
        for process in processes:
            process.stop()
        _drop_schemas()


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def prefixed_clients(
    prefixed_servers: tuple[ServeProcess, ServeProcess],
) -> AsyncIterator[tuple[ScenarioClient, ScenarioClient]]:
    pair = [
        await ScenarioClient.connect(process.base_url, process.variant.agent_id) for process in prefixed_servers
    ]
    try:
        yield pair[0], pair[1]
    finally:
        for client in pair:
            await client.close()


def _rows(table: str, where: str = "TRUE", *params: str) -> int:
    """Rows of ``table`` matching ``where``; 0 when the table does not exist."""
    with psycopg.connect(postgres_url()) as connection:
        if connection.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is None:
            return 0
        return connection.execute(f"SELECT count(*) FROM {table} WHERE {where}", params).fetchone()[0]


@pytest.mark.command("ask")
async def test_a_conversation_paused_on_one_server_is_resumed_on_the_other(
    framework: Framework,
    prefixed_clients: tuple[ScenarioClient, ScenarioClient],
) -> None:
    first, second = prefixed_clients

    opened = final_task(await first.send("ask"))
    assert opened.state == "INPUT_REQUIRED"

    events = await second.send(ANSWER, task_id=opened.task_id, context_id=opened.context_id)

    assert final_task(events).state == "COMPLETED"
    assert ask_answer_text(ANSWER) in reply_texts(events)
    assert (await first.get_task(opened.task_id)).status.state == TaskState.TASK_STATE_COMPLETED

    names = schema_names(PREFIX)
    assert _rows(qualified(names.sdk, "tasks"), "id::text = %s", opened.task_id) == 1
    assert _rows(qualified("aion", "tasks"), "id::text = %s", opened.task_id) == 0
    if framework.name == "langgraph":
        assert _rows(qualified(names.langgraph, "checkpoints")) > 0
    else:
        assert _rows(qualified(names.adk, "sessions")) > 0
