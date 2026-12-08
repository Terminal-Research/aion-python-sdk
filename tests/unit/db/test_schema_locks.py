"""The advisory lock each set of tables is migrated under, per schema."""

from __future__ import annotations

import pytest

from aion.db.postgres.constants import ADK_SETUP_LOCK_KEY, LANGGRAPH_SETUP_LOCK_KEY, MIGRATION_ADVISORY_LOCK_KEY
from aion.db.postgres.schemas import (
    ADK_SETUP_LOCK,
    LANGGRAPH_SETUP_LOCK,
    MIGRATION_LOCK,
    AdvisoryLock,
    stable_int4,
)


@pytest.mark.parametrize(
    "lock, schema, key",
    [
        (MIGRATION_LOCK, "aion", MIGRATION_ADVISORY_LOCK_KEY),
        (LANGGRAPH_SETUP_LOCK, "aion_langgraph", LANGGRAPH_SETUP_LOCK_KEY),
        (ADK_SETUP_LOCK, "aion_adk", ADK_SETUP_LOCK_KEY),
    ],
)
def test_a_schema_without_a_prefix_keeps_the_single_key_every_release_takes(lock, schema, key):
    """An older release and this one, both without a prefix, still take turns."""
    assert lock.of(schema) == AdvisoryLock((key,))


def test_a_prefixed_schema_takes_a_pair_of_its_class_and_its_name():
    lock = MIGRATION_LOCK.of("support_aion")

    assert lock.keys == (MIGRATION_LOCK.lock_class, stable_int4("support_aion"))


def test_deployments_with_different_prefixes_take_different_locks():
    assert MIGRATION_LOCK.of("support_aion") != MIGRATION_LOCK.of("sales_aion")
    assert MIGRATION_LOCK.of("MyTestDB_aion") != MIGRATION_LOCK.of("mytestdb_aion")


def test_the_sets_of_tables_of_one_schema_name_take_different_locks():
    classes = {lock.lock_class for lock in (MIGRATION_LOCK, LANGGRAPH_SETUP_LOCK, ADK_SETUP_LOCK)}

    assert len(classes) == 3
    assert all(-(2**31) <= value < 2**31 for value in classes)


def test_the_hash_of_a_name_is_the_same_in_every_process():
    assert stable_int4("support_aion") == stable_int4("support_aion")
    assert -(2**31) <= stable_int4("support_aion") < 2**31


def test_the_lock_call_matches_its_form_for_either_driver():
    single = AdvisoryLock((7,))
    pair = AdvisoryLock((1, 2))

    assert single.psycopg("pg_advisory_lock") == ("SELECT pg_advisory_lock(%s::bigint)", (7,))
    assert pair.psycopg("pg_try_advisory_lock") == ("SELECT pg_try_advisory_lock(%s::integer, %s::integer)", (1, 2))
    assert single.sqlalchemy("pg_advisory_unlock") == (
        "SELECT pg_advisory_unlock(CAST(:lock_key AS BIGINT))",
        {"lock_key": 7},
    )
    assert pair.sqlalchemy("pg_advisory_lock") == (
        "SELECT pg_advisory_lock(CAST(:lock_class AS INTEGER), CAST(:lock_key AS INTEGER))",
        {"lock_class": 1, "lock_key": 2},
    )
