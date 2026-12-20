"""Deployments that share one database, each in the schemas of its own prefix.

``POSTGRES_SCHEMA_PREFIX`` puts a deployment's three schemas behind a prefix:
``support`` keeps its tables in ``support_aion``, ``support_aion_langgraph`` and
``support_aion_adk``. The ``aion db`` commands run here as an operator runs them -
a process of their own, configured by the environment alone, in a directory
without ``aion.yaml`` - and the stores as a server opens them.

The prefixes are mixed case and hyphenated on purpose: the SDK quotes every
schema name it writes into SQL, so ``MyTestDB`` is the schema
``MyTestDB_aion`` and never a lower-case one beside it.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import AsyncIterator, Optional
from urllib.parse import quote, urlsplit, urlunsplit

import psycopg
import pytest
from a2a.server.context import ServerCallContext
from a2a.types import Task, TaskState, TaskStatus
from alembic import command as alembic
from psycopg import errors as pg_errors
from psycopg import sql

from aion.db.postgres.manager import db_manager
from aion.db.postgres.migrations.env import config as alembic_config
from aion.db.postgres.schemas import MIGRATION_LOCK
from aion.db.postgres.utils import convert_pg_url
from aion.db.schema_names import qualified, schema_names
from aion.db.settings import db_settings
from aion.server.database import prepare_database

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")

pytestmark = pytest.mark.skipif(not POSTGRES_TEST_URL, reason="POSTGRES_TEST_URL is not set")

COMMAND_TIMEOUT = 180
"""Seconds one ``aion db`` command may take: a full migration of all three schemas."""


def _admin_url() -> str:
    return convert_pg_url(POSTGRES_TEST_URL, driver=None)


def _url_as(user: str, password: str) -> str:
    """The test database, logged in as ``user``."""
    parts = urlsplit(_admin_url())
    host = parts.netloc.rsplit("@", 1)[-1]
    netloc = f"{quote(user, safe='')}:{quote(password, safe='')}@{host}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _unique(stem: str) -> str:
    return f"{stem}{uuid.uuid4().hex[:8]}"


class Command:
    """``aion db`` as an operator runs it: the environment names the database and the prefix."""

    def __init__(self, directory: Path) -> None:
        # No aion.yaml and no .env here: the commands need neither.
        self.directory = directory

    def environment(self, url: str, prefix: Optional[str]) -> dict[str, str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("POSTGRES_", "AION_", "DB_"))
        }
        env.update(POSTGRES_URL=url, PYTHON_DOTENV_DISABLED="1")
        if prefix is not None:
            env["POSTGRES_SCHEMA_PREFIX"] = prefix
        return env

    async def start(self, *args: str, url: str, prefix: Optional[str]) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            sys.executable, "-m", "aion.cli", "db", *args,
            cwd=self.directory,
            env=self.environment(url, prefix),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

    async def run(self, *args: str, url: Optional[str] = None, prefix: Optional[str]) -> tuple[int, str]:
        process = await self.start(*args, url=url or _admin_url(), prefix=prefix)
        return await finished(process)


async def finished(process: asyncio.subprocess.Process) -> tuple[int, str]:
    """The exit code and the output of a command started with :meth:`Command.start`."""
    output, _ = await asyncio.wait_for(process.communicate(), COMMAND_TIMEOUT)
    return process.returncode, output.decode()


@pytest.fixture
def command(tmp_path: Path) -> Command:
    return Command(tmp_path)


class Cleanup:
    """The schemas and logins a test made, dropped when it ends."""

    def __init__(self) -> None:
        self.prefixes: list[str] = []
        self.roles: list[str] = []

    def prefix(self, stem: str) -> str:
        prefix = _unique(stem)
        self.prefixes.append(prefix)
        return prefix

    def role(self, stem: str) -> tuple[str, str]:
        name = _unique(stem)
        password = uuid.uuid4().hex
        with psycopg.connect(_admin_url(), autocommit=True) as connection:
            connection.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(name), sql.Literal(password))
            )
        self.roles.append(name)
        return name, password

    def drop(self) -> None:
        with psycopg.connect(_admin_url(), autocommit=True) as connection:
            for prefix in self.prefixes:
                for schema in schema_names(prefix).all():
                    connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
            for role in self.roles:
                connection.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
                connection.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@pytest.fixture
def cleanup():
    made = Cleanup()
    try:
        yield made
    finally:
        made.drop()


@pytest.fixture
def configured():
    """Restore the process's database settings after a test that opens stores as a deployment."""
    url, prefix = db_settings.pg_url, db_settings.schema_prefix
    migration_url = alembic_config.get_main_option("sqlalchemy.url")
    try:
        yield
    finally:
        db_settings.pg_url, db_settings.schema_prefix = url, prefix
        alembic_config.set_main_option("sqlalchemy.url", migration_url)


def _schemas_like(prefix: str) -> set[str]:
    """Every schema whose name matches ``prefix``'s schemas when case is ignored."""
    with psycopg.connect(_admin_url()) as connection:
        rows = connection.execute(
            "SELECT nspname FROM pg_namespace WHERE lower(nspname) LIKE lower(%s)",
            (prefix.replace("_", r"\_") + r"\_aion%",),
        ).fetchall()
    return {row[0] for row in rows}


def _table(schema: str, table: str) -> Optional[str]:
    with psycopg.connect(_admin_url()) as connection:
        return connection.execute("SELECT to_regclass(%s)::text", (qualified(schema, table),)).fetchone()[0]


def _create_schemas_for(prefix: str, role: str) -> None:
    """What an administrator does for a deployment's login: its three schemas, owned by it."""
    with psycopg.connect(_admin_url(), autocommit=True) as connection:
        for schema in schema_names(prefix).all():
            connection.execute(
                sql.SQL("CREATE SCHEMA {} AUTHORIZATION {}").format(sql.Identifier(schema), sql.Identifier(role))
            )


def _assert_current(output: str) -> None:
    # CLI output also contains logging and any warnings from framework imports.
    for name in ("SDK tables", "LangGraph checkpoint and store tables", "ADK tables"):
        assert any(line.startswith(f"{name}: current (") for line in output.splitlines()), output


@pytest.mark.parametrize("stem", ["MyTestDB", "sales-eu-"])
async def test_migrate_and_check_work_in_the_prefixed_schemas(command, cleanup, stem):
    prefix = cleanup.prefix(stem)
    names = schema_names(prefix)

    code, output = await command.run("migrate", prefix=prefix)
    assert code == 0, output
    assert f'"{names.sdk}", "{names.langgraph}", "{names.adk}"' in output

    assert _schemas_like(prefix) == set(names.all())
    assert _table(names.sdk, "tasks") is not None
    assert _table(names.sdk, "alembic_version") is not None
    assert _table(names.langgraph, "checkpoints") is not None
    assert _table(names.adk, "sessions") is not None

    code, output = await command.run("check", prefix=prefix)
    assert code == 0, output
    assert f'Schemas: "{names.sdk}", "{names.langgraph}", "{names.adk}"' in output.splitlines()
    _assert_current(output)


async def test_check_reports_each_deployment_on_its_own(command, cleanup):
    migrated = cleanup.prefix("sales")
    empty = cleanup.prefix("support")
    code, output = await command.run("migrate", prefix=migrated)
    assert code == 0, output

    code, output = await command.run("check", prefix=migrated)
    assert code == 0, output
    _assert_current(output)

    code, output = await command.run("check", prefix=empty)
    assert code != 0, output
    assert f'Schemas: "{empty}_aion"' in output
    assert "behind" in output
    assert _schemas_like(empty) == set()


async def _wait_for_advisory_waiters(count: int) -> None:
    """Return once ``count`` sessions of this database wait on an advisory lock."""
    deadline = time.monotonic() + 60
    async with await psycopg.AsyncConnection.connect(_admin_url(), autocommit=True) as monitor:
        while True:
            cursor = await monitor.execute(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
            )
            (waiting,) = await cursor.fetchone()
            if waiting >= count:
                return
            if time.monotonic() > deadline:
                raise AssertionError(f"{waiting} of {count} sessions wait on an advisory lock")
            await asyncio.sleep(0.1)


async def test_deployments_migrate_side_by_side_and_replicas_take_turns(command, cleanup):
    first = cleanup.prefix("First-")
    second = cleanup.prefix("second-")

    # Replicas of both deployments migrating at once.
    processes = [
        await command.start("migrate", url=_admin_url(), prefix=prefix)
        for prefix in (first, second, first, second)
    ]
    results = [await finished(process) for process in processes]
    assert [code for code, _ in results] == [0] * 4, results

    # While one deployment's migration lock is held, the other deployment
    # migrates, and a replica of the first waits for the lock.
    third = cleanup.prefix("third-")
    lock = MIGRATION_LOCK.of(schema_names(first).sdk)
    async with await psycopg.AsyncConnection.connect(_admin_url(), autocommit=True) as holder:
        await holder.execute(*lock.psycopg("pg_advisory_lock"))
        try:
            code, output = await command.run("migrate", prefix=third)
            assert code == 0, output

            waiting = await command.start("migrate", url=_admin_url(), prefix=first)
            await _wait_for_advisory_waiters(1)
            assert waiting.returncode is None
        finally:
            await holder.execute(*lock.psycopg("pg_advisory_unlock"))
    code, output = await finished(waiting)
    assert code == 0, output

    for prefix in (first, second, third):
        code, output = await command.run("check", prefix=prefix)
        assert code == 0, output
        _assert_current(output)


@asynccontextmanager
async def _deployment(url: str, prefix: str) -> AsyncIterator[None]:
    """The process's database manager opened as a deployment with ``prefix`` opens it."""
    db_settings.pg_url = url
    db_settings.schema_prefix = prefix
    alembic_config.set_main_option("sqlalchemy.url", convert_pg_url(url, driver="psycopg"))
    await db_manager.initialize(url)
    try:
        yield
    finally:
        await db_manager.close()


async def _save_and_read(agent_id: str) -> tuple[str, str]:
    """Save a task and a checkpoint through the SDK's stores, then read both back."""
    from langgraph.checkpoint.base import empty_checkpoint

    from aion.langgraph.server.checkpoint.backends.postgres import AionAsyncPostgresSaver
    from aion.server.tasks.stores.postgres_task_store import PostgresTaskStore

    store = PostgresTaskStore(agent_id=agent_id)
    task_id = str(uuid.uuid4())
    await store.save(
        Task(id=task_id, context_id=str(uuid.uuid4()), status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED)),
        ServerCallContext(),
    )
    assert (await store.get(task_id, ServerCallContext())).id == task_id

    saver = AionAsyncPostgresSaver(conn=db_manager.get_pool())
    thread_id = f"thread-{uuid.uuid4().hex}"
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    checkpoint = empty_checkpoint()
    await saver.aput(config, checkpoint, {"source": "input", "step": -1}, {})
    stored = await saver.aget_tuple(config)
    assert stored is not None and stored.checkpoint["id"] == checkpoint["id"]
    return task_id, thread_id


async def test_restricted_logins_keep_to_their_own_schemas(command, cleanup, configured):
    """Each login owns the schemas made for it and may not even look into the other's."""
    deployments = {}
    for stem in ("support", "sales"):
        prefix = cleanup.prefix(stem)
        role, password = cleanup.role(f"{stem}_login_")
        _create_schemas_for(prefix, role)
        url = _url_as(role, password)
        code, output = await command.run("migrate", url=url, prefix=prefix)
        assert code == 0, output
        deployments[stem] = (prefix, role, url)

    saved = {}
    for stem, (prefix, _, url) in deployments.items():
        async with _deployment(url, prefix):
            saved[stem] = await _save_and_read(f"{stem}-agent")

    for stem, other in (("support", "sales"), ("sales", "support")):
        _, _, url = deployments[stem]
        other_names = schema_names(deployments[other][0])
        task_id, thread_id = saved[other]
        with psycopg.connect(url, autocommit=True) as connection:
            with pytest.raises(pg_errors.InsufficientPrivilege):
                connection.execute(f"SELECT 1 FROM {qualified(other_names.sdk, 'tasks')}")
            with pytest.raises(pg_errors.InsufficientPrivilege):
                connection.execute(f"SELECT 1 FROM {qualified(other_names.langgraph, 'checkpoints')}")
        names = schema_names(deployments[stem][0])
        with psycopg.connect(_admin_url()) as connection:
            assert connection.execute(
                f"SELECT count(*) FROM {qualified(names.sdk, 'tasks')} WHERE id = %s", (uuid.UUID(task_id),)
            ).fetchone() == (0,)
            assert connection.execute(
                f"SELECT count(*) FROM {qualified(names.langgraph, 'checkpoints')} WHERE thread_id = %s",
                (thread_id,),
            ).fetchone() == (0,)


async def test_a_missing_schema_the_login_cannot_create_is_named_with_how_to_create_it(command, cleanup):
    prefix = cleanup.prefix("MissingDB")
    role, password = cleanup.role("missing_login_")

    code, output = await command.run("migrate", url=_url_as(role, password), prefix=prefix)

    assert code != 0, output
    assert f'Schema "{prefix}_aion" does not exist and user {role} cannot create it' in output
    assert f'CREATE SCHEMA "{prefix}_aion" AUTHORIZATION "{role}"' in output
    assert password not in output
    assert "psycopg.errors" not in output
    assert _schemas_like(prefix) == set()


async def test_a_current_sdk_schema_needs_no_create_permission(command, cleanup, configured):
    prefix = cleanup.prefix("Runtime-")
    names = schema_names(prefix)
    role, password = cleanup.role("runtime_")
    url = _url_as(role, password)
    code, output = await command.run("migrate", prefix=prefix)
    assert code == 0, output

    # The framework setup routines still issue CREATE TABLE IF NOT EXISTS.
    # Only the SDK schema withholds CREATE from the runtime login.
    with psycopg.connect(_admin_url()) as connection:
        for name in names.all():
            schema, login = sql.Identifier(name), sql.Identifier(role)
            connection.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, login))
            connection.execute(
                sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {} TO {}").format(schema, login)
            )
            if name != names.sdk:
                connection.execute(sql.SQL("GRANT CREATE ON SCHEMA {} TO {}").format(schema, login))

    with psycopg.connect(url) as connection:
        assert not connection.execute(
            "SELECT has_schema_privilege(current_user, %s, 'CREATE')", (names.sdk,)
        ).fetchone()[0]
    async with _deployment(url, prefix):
        await prepare_database(db_manager)
        await _save_and_read("restricted-agent")

    code, output = await command.run("migrate", url=url, prefix=prefix)
    assert code == 0, output


async def test_a_denied_table_creation_stops_startup_and_migrate(command, cleanup, configured):
    prefix = cleanup.prefix("Table-")
    schema = schema_names(prefix).sdk
    role, password = cleanup.role("table_login_")
    url = _url_as(role, password)
    with psycopg.connect(_admin_url()) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        connection.execute(
            sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(schema), sql.Identifier(role))
        )

    async with _deployment(url, prefix):
        with pytest.raises(PermissionError) as denied:
            await prepare_database(db_manager)
    assert f'CREATE TABLE in schema "{schema}"' in str(denied.value)

    code, output = await command.run("migrate", url=url, prefix=prefix)
    assert code != 0, output
    assert str(denied.value) in output
    assert "psycopg.errors" not in output
    assert "[SQL:" not in output
    assert password not in output
    assert _table(schema, "alembic_version") is None


async def test_a_denied_upgrade_preserves_the_previous_revision(command, cleanup, configured, monkeypatch):
    """Revision 012 creates an index which only the owner of task_events can add."""
    prefix = cleanup.prefix("Upgrade-")
    schema = schema_names(prefix).sdk
    db_settings.pg_url = _admin_url()
    db_settings.schema_prefix = prefix
    monkeypatch.setattr(alembic_config, "cmd_opts", SimpleNamespace())
    alembic.upgrade(alembic_config, "011")

    role, password = cleanup.role("upgrade_login_")
    with psycopg.connect(_admin_url()) as connection:
        connection.execute(
            sql.SQL("GRANT USAGE, CREATE ON SCHEMA {} TO {}").format(sql.Identifier(schema), sql.Identifier(role))
        )
        connection.execute(
            sql.SQL("GRANT SELECT, UPDATE ON {}.alembic_version TO {}").format(
                sql.Identifier(schema), sql.Identifier(role)
            )
        )

    code, output = await command.run("migrate", url=_url_as(role, password), prefix=prefix)
    assert code != 0, output
    assert f'Permission denied for CREATE INDEX in schema "{schema}"' in output
    assert "task_events" not in output
    assert password not in output
    with psycopg.connect(_admin_url()) as connection:
        revision = connection.execute(f"SELECT version_num FROM {qualified(schema, 'alembic_version')}").fetchone()
    assert revision == ("011",)
    code, output = await command.run("migrate", prefix=prefix)
    assert code == 0, output
