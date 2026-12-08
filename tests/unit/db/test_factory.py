"""How ``DbFactory`` refuses a database ``POSTGRES_URL`` names but that does not answer.

Focus areas:
  - The error is a configuration error carrying the driver's reason, never
    the password, and the server does not fall back to memory.
  - Without ``POSTGRES_URL`` there is nothing to connect to.
"""

import socket
from unittest.mock import AsyncMock, Mock

import pytest

from aion.core.exceptions import ConfigurationError
from aion.db.postgres.errors import DatabaseUnavailableError
from aion.db.postgres.factory import DbFactory
from aion.db.settings import db_settings


@pytest.fixture
def closed_port() -> int:
    """A local port nothing listens on: reserved, never accepting."""
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        yield reserved.getsockname()[1]


def _factory() -> DbFactory:
    manager = Mock(is_initialized=False)
    manager.initialize = AsyncMock()
    return DbFactory(db_manager=manager)


async def test_an_unreachable_database_stops_startup_with_the_drivers_reason(monkeypatch, closed_port) -> None:
    monkeypatch.setattr(
        db_settings, "pg_url", f"postgresql://probe:PRIVATE_PASSWORD@127.0.0.1:{closed_port}/probe?connect_timeout=2")
    factory = _factory()

    with pytest.raises(DatabaseUnavailableError) as caught:
        await factory.initialize()

    message = str(caught.value)
    assert isinstance(caught.value, ConfigurationError)
    assert isinstance(caught.value, RuntimeError)
    assert message.startswith(f"Cannot connect to the database POSTGRES_URL names (127.0.0.1:{closed_port}/probe): ")
    assert "\n" not in message
    assert "PRIVATE_PASSWORD" not in message
    factory.db_manager.initialize.assert_not_awaited()


async def test_without_postgres_url_nothing_is_connected(monkeypatch) -> None:
    monkeypatch.setattr(db_settings, "pg_url", None)
    factory = _factory()

    assert await factory.initialize() is False
    factory.db_manager.initialize.assert_not_awaited()
