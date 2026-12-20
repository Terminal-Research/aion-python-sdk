"""Database preparation failures can reach both a CLI user and a server traceback."""

import traceback

import psycopg
import pytest
from sqlalchemy import exc

from aion.db.postgres.errors import DatabasePermissionError
from aion.db.postgres.schemas import schema_operation


@pytest.mark.parametrize(
    ("error", "expected", "operation"),
    [
        (psycopg.errors.InsufficientPrivilege("sensitive_detail"), PermissionError, "checkpoint migration"),
        (
            exc.ProgrammingError(
                "ALTER TABLE sensitive_table", {}, psycopg.errors.InsufficientPrivilege("sensitive_detail")
            ),
            PermissionError,
            "ALTER TABLE",
        ),
        (
            exc.OperationalError(
                "SELECT sensitive_value", {"key": "sensitive_key"}, psycopg.OperationalError("sensitive_detail")
            ),
            RuntimeError,
            "SELECT",
        ),
    ],
)
def test_schema_errors_name_the_step_without_driver_text_or_sql(error, expected, operation):
    with pytest.raises(expected) as raised:
        with schema_operation("My-App_aion", "checkpoint migration"):
            raise error
    if expected is PermissionError:
        assert isinstance(raised.value, DatabasePermissionError)
    assert f'{operation} in schema "My-App_aion"' in str(raised.value)
    assert "sensitive_" not in "".join(traceback.format_exception(raised.value))
