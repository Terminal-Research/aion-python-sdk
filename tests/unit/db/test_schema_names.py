"""The schema names a deployment's prefix gives, and how the SDK writes them into SQL."""

from __future__ import annotations

import pytest

from aion.db import schema_names as names
from aion.db.schema_names import (
    MAX_SCHEMA_PREFIX_LENGTH,
    prefixed,
    qualified,
    quote_identifier,
    schema_names,
    search_path_option,
)
from aion.db.settings import db_settings


@pytest.fixture
def prefix(monkeypatch):
    def set_prefix(value):
        monkeypatch.setattr(db_settings, "schema_prefix", value)

    return set_prefix


def test_without_a_prefix_the_schemas_are_the_ones_the_sdk_always_had(prefix):
    prefix(None)

    assert schema_names().all() == ("aion", "aion_langgraph", "aion_adk")
    assert (names.sdk_schema(), names.langgraph_schema(), names.adk_schema()) == schema_names().all()


def test_a_prefix_goes_in_front_of_every_schema_with_its_case_kept(prefix):
    prefix("MyTestDB")

    assert schema_names().all() == ("MyTestDB_aion", "MyTestDB_aion_langgraph", "MyTestDB_aion_adk")
    assert schema_names().prefix == "MyTestDB"


def test_an_explicit_prefix_wins_over_the_configured_one(prefix):
    prefix("support")

    assert prefixed("aion", "sales") == "sales_aion"
    assert schema_names("sales").sdk == "sales_aion"
    assert schema_names("").sdk == "aion"


def test_the_longest_prefix_keeps_every_name_within_postgres_identifier_length():
    longest = schema_names("p" * MAX_SCHEMA_PREFIX_LENGTH)

    assert MAX_SCHEMA_PREFIX_LENGTH == 48
    assert max(len(name.encode()) for name in longest.all()) == 63


def test_names_are_written_into_sql_as_quoted_identifiers():
    assert quote_identifier("MyTestDB_aion") == '"MyTestDB_aion"'
    assert quote_identifier('a"b') == '"a""b"'
    assert qualified("sales-eu_aion", "tasks") == '"sales-eu_aion"."tasks"'


def test_search_path_uses_a_separate_pooler_flag_and_preserves_the_quoted_identifier():
    assert search_path_option("aion") == '-c search_path="aion"'
    assert search_path_option("MyTestDB_aion") == '-c search_path="MyTestDB_aion"'
    assert search_path_option("a b\\c") == '-c search_path="a\\ b\\\\c"'
