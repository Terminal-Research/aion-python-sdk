"""Tests for aion.db.settings.DatabaseSettings — URL parsing logic."""

import pytest
from pydantic import ValidationError

from aion.db.settings import DatabaseSettings


def _db(url: str | None) -> DatabaseSettings:
    return DatabaseSettings(POSTGRES_URL=url)


class TestDatabaseSettingsUrlParsing:
    def test_none_url_is_not_valid(self):
        """Verify that none URL is not valid."""
        db = _db(None)
        assert db.is_valid_pg_url() is False

    def test_none_url_properties_return_none(self):
        """Verify that none URL properties return none."""
        db = _db(None)
        assert db.pg_host is None
        assert db.pg_port is None
        assert db.pg_user_name is None
        assert db.pg_user_password is None
        assert db.pg_db_name is None

    def test_valid_url_parsed_correctly(self):
        """Verify that valid URL parsed correctly."""
        db = _db("postgresql://alice:secret@db.host:5432/mydb")
        assert db.pg_host == "db.host"
        assert db.pg_port == 5432
        assert db.pg_user_name == "alice"
        assert db.pg_user_password == "secret"
        assert db.pg_db_name == "mydb"

    def test_non_postgresql_scheme_raises_validation_error(self):
        """Verify that non postgresql scheme raises validation error."""
        with pytest.raises(ValidationError):
            DatabaseSettings(POSTGRES_URL="mysql://user:pass@host/db")

    def test_url_without_port_returns_none_for_pg_port(self):
        """Verify that URL without port returns none for PostgreSQL port."""
        db = _db("postgresql://user:pass@host/db")
        assert db.pg_port is None
        assert db.pg_host == "host"

    def test_url_without_credentials_returns_none(self):
        """Verify that URL without credentials returns none."""
        db = _db("postgresql://host:5432/db")
        assert db.pg_user_name is None
        assert db.pg_user_password is None


@pytest.mark.parametrize("url", [
    "postgres://alice:PRIVATE_PASSWORD@db.host/example",
    "postgresql://alice:PRIVATE_PASSWORD@[invalid/example",
    "postgresql:///PRIVATE_PASSWORD",
])
def test_invalid_url_error_names_setting_without_echoing_credentials(url):
    with pytest.raises(ValidationError) as caught:
        DatabaseSettings(POSTGRES_URL=url)

    message = str(caught.value)
    assert "POSTGRES_URL" in message
    assert "PostgreSQL URL" in message
    assert "PRIVATE_PASSWORD" not in message
    assert url not in message


class TestSchemaPrefix:
    """``POSTGRES_SCHEMA_PREFIX`` is checked when the settings are read, before anything connects."""

    @pytest.mark.parametrize("value", [None, ""])
    def test_unset_or_empty_means_no_prefix(self, value):
        assert DatabaseSettings(POSTGRES_SCHEMA_PREFIX=value).schema_prefix is None

    @pytest.mark.parametrize("value", ["support", "MyTestDB", "sales-eu", "sales_2", "p" * 48, "pgx"])
    def test_a_valid_prefix_is_kept_as_written(self, value):
        assert DatabaseSettings(POSTGRES_SCHEMA_PREFIX=value).schema_prefix == value

    @pytest.mark.parametrize(
        "value",
        [
            "p" * 49,  # support_aion_langgraph would be cut at PostgreSQL's 63 bytes
            "2sales",  # starts with a digit
            "_sales",  # starts with an underscore
            "my test",  # a space
            'my"test',  # a quote
            "sales.eu",  # a dot
            "séo",  # not ASCII
            "pg",  # pg_aion is a name PostgreSQL keeps for itself
            "pg_sales",
        ],
    )
    def test_a_prefix_that_cannot_name_the_schemas_is_refused(self, value):
        with pytest.raises(ValidationError, match="POSTGRES_SCHEMA_PREFIX must be letters, digits, _ and -"):
            DatabaseSettings(POSTGRES_SCHEMA_PREFIX=value)
