"""``load_env_settings``: a bad environment variable becomes a ConfigurationError naming it."""

from typing import Optional

import pytest
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings

from aion.core.exceptions import ConfigurationError
from aion.core.utils.env_settings import load_env_settings


class _Settings(BaseSettings):
    timeout: float = Field(default=1.0, alias="PROBE_TIMEOUT")
    retries: int = Field(default=3, alias="PROBE_RETRIES")
    prefix: Optional[str] = Field(default=None, alias="PROBE_PREFIX")
    url: Optional[str] = Field(default=None, alias="PROBE_URL")

    @field_validator("prefix")
    @classmethod
    def _prefix(cls, value):
        if value is not None and not value.isalpha():
            raise ValueError("PROBE_PREFIX must be letters only")
        return value

    @field_validator("url")
    @classmethod
    def _url(cls, value):
        if value is not None and not value.startswith("postgresql://"):
            raise ValueError("expected postgresql://")
        return value


def test_valid_environment_gives_the_settings(monkeypatch) -> None:
    monkeypatch.setenv("PROBE_TIMEOUT", "2.5")

    assert load_env_settings(_Settings).timeout == 2.5


def test_a_wrong_type_names_the_variable(monkeypatch) -> None:
    monkeypatch.setenv("PROBE_TIMEOUT", "abc")

    with pytest.raises(ConfigurationError) as caught:
        load_env_settings(_Settings)

    assert str(caught.value) == (
        "PROBE_TIMEOUT is invalid: Input should be a valid number, unable to parse string as a number")


def test_a_validator_message_that_names_the_variable_is_kept_as_it_is(monkeypatch) -> None:
    monkeypatch.setenv("PROBE_PREFIX", "pg_x")

    with pytest.raises(ConfigurationError) as caught:
        load_env_settings(_Settings)

    assert str(caught.value) == "PROBE_PREFIX must be letters only"


def test_every_bad_variable_is_named(monkeypatch) -> None:
    monkeypatch.setenv("PROBE_TIMEOUT", "abc")
    monkeypatch.setenv("PROBE_RETRIES", "many")

    with pytest.raises(ConfigurationError) as caught:
        load_env_settings(_Settings)

    assert str(caught.value).startswith("PROBE_TIMEOUT is invalid: ")
    assert "; PROBE_RETRIES is invalid: " in str(caught.value)


def test_the_refused_value_is_not_repeated(monkeypatch) -> None:
    """A variable may hold a password, as a database URL does."""
    monkeypatch.setenv("PROBE_URL", "mysql://user:s3cret@host/db")

    with pytest.raises(ConfigurationError) as caught:
        load_env_settings(_Settings)

    assert str(caught.value) == "PROBE_URL is invalid: expected postgresql://"
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
