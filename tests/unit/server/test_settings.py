"""Tests for aion.server.settings.AppSettings."""

import pytest
from pydantic import ValidationError

from aion.server.settings import AppSettings


@pytest.mark.parametrize("version", [None, "not-a-version"])
def test_attempt_cannot_claim_an_unidentified_version(version):
    """VERSION_ID can resolve later, but proof requires both valid UUIDs."""
    settings = AppSettings(
        VERSION_ID=version,
        AION_RUNTIME_ATTEMPT_ID="00000000-0000-0000-0000-000000000002",
    )
    with pytest.raises(ValidationError):
        settings.runtime_identity()


def test_malformed_attempt_stops_configuration():
    """A bad deployment setting must not silently become legacy registration."""
    with pytest.raises(ValidationError):
        AppSettings(AION_RUNTIME_ATTEMPT_ID="not-an-attempt")


class TestAppSettings:
    def test_logstash_not_configured_when_both_missing(self):
        """Verify that Logstash not configured when both missing."""
        s = AppSettings(LOGSTASH_HOST=None, LOGSTASH_PORT=None)
        assert s.is_logstash_configured is False

    def test_logstash_not_configured_when_only_host_set(self):
        """Verify that Logstash not configured when only host set."""
        s = AppSettings(LOGSTASH_HOST="logs.host", LOGSTASH_PORT=None)
        assert s.is_logstash_configured is False

    def test_logstash_not_configured_when_only_port_set(self):
        """Verify that Logstash not configured when only port set."""
        s = AppSettings(LOGSTASH_HOST=None, LOGSTASH_PORT=5044)
        assert s.is_logstash_configured is False

    def test_logstash_configured_when_both_set(self):
        """Verify that Logstash configured when both set."""
        s = AppSettings(LOGSTASH_HOST="logs.host", LOGSTASH_PORT=5044)
        assert s.is_logstash_configured is True


def test_encryption_key_without_cryptography_names_the_server_extras(
    run_python_without,
) -> None:
    """The key is unusable without a library only a server extra installs.

    A subprocess, because cryptography is imported by the time this module is
    collected and the message only exists on the path where it is not.
    """
    result = run_python_without(
        ("cryptography",),
        """
        from aion.server.settings import AppSettings

        try:
            AppSettings(ENCRYPTION_KEY="not-a-key")
        except Exception as exc:
            print(exc)
        """,
    )

    assert result.returncode == 0, result.stderr
    assert "ENCRYPTION_KEY is set but" in result.stdout
    assert 'pip install "aionto-sdk[langgraph-server]"' in result.stdout
    assert 'pip install "aionto-sdk[adk-server]"' in result.stdout
    assert "[server]" not in result.stdout


class TestPublicUrl:
    """AION_PUBLIC_URL: the public address of the proxy, checked when the settings are read."""

    def test_unset_and_blank_mean_no_public_address(self):
        """Without it the card keeps the local address."""
        assert AppSettings().public_url is None
        assert AppSettings(AION_PUBLIC_URL="  ").public_url is None

    @pytest.mark.parametrize(("value", "expected"), [
        ("https://agents.example.com", "https://agents.example.com"),
        ("https://agents.example.com/", "https://agents.example.com"),
        (" http://localhost:8000// ", "http://localhost:8000"),
        ("https://example.com/aion/", "https://example.com/aion"),
    ])
    def test_a_trailing_slash_and_whitespace_are_dropped(self, value, expected):
        """The agent path is appended as is, so the base must not end in a slash."""
        assert AppSettings(AION_PUBLIC_URL=value).public_url == expected

    @pytest.mark.parametrize("value", [
        "agents.example.com",
        "/agents",
        "ftp://agents.example.com",
        "https://",
        "https://agents.example.com:port",
    ])
    def test_an_address_that_is_not_absolute_http_is_refused(self, value):
        """A relative or malformed address would reach every card unnoticed."""
        with pytest.raises(ValidationError, match="absolute http or https address"):
            AppSettings(AION_PUBLIC_URL=value)

    @pytest.mark.parametrize("value", [
        "https://agents.example.com?region=eu",
        "https://agents.example.com#top",
        "https://agents.example.com/?",
    ])
    def test_a_query_or_a_fragment_is_refused(self, value):
        """The agent path is appended to the address, after which neither would make sense."""
        with pytest.raises(ValidationError, match="query or a fragment"):
            AppSettings(AION_PUBLIC_URL=value)

    def test_a_refused_value_names_the_variable_at_startup(self, monkeypatch):
        """The settings are read from the environment as the server starts."""
        from aion.core.exceptions import ConfigurationError
        from aion.core.utils.env_settings import load_env_settings

        monkeypatch.setenv("AION_PUBLIC_URL", "agents.example.com")

        with pytest.raises(ConfigurationError, match="AION_PUBLIC_URL must be an absolute"):
            load_env_settings(AppSettings)
