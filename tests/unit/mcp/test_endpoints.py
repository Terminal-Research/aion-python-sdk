"""Tests for remote Aion MCP endpoint helpers."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID

import pytest

from aion.api.control_plane import (
    AION_METATOOLS_MCP_CAPABILITY_KEY,
    AION_PRINCIPAL_SELECTOR_HEADER,
    CapabilityKind,
    CapabilityReference,
    CapabilitySubjectSource,
    CapabilitySubject,
    RuntimeCapabilityReference,
)
from aion.api.exceptions import AionAuthenticationError
from aion.core.constants import AION_USAGE_ATTRIBUTION_HEADER
from aion.mcp import (
    AionMcpEndpoint,
    aion_mcp_endpoint,
    aion_mcp_endpoint_sync,
    aion_mcp_authorization_headers,
    aion_runtime_context_mcp_endpoints_sync,
)
from aion.mcp import endpoints
from aion.mcp.endpoints import aion_mcp_http_client
from tests.unit.support.mcp import streamable_http_transport


class FakeAsyncTokenManager:
    """Async token manager that returns a fixed token."""

    def __init__(self, token: str | None) -> None:
        self.token = token

    async def get_token(self) -> str | None:
        """Return the configured token."""
        return self.token


class FakeSyncTokenManager:
    """Synchronous token manager that returns a fixed token."""

    def __init__(self, token: str | None) -> None:
        self.token = token

    def get_token_sync(self) -> str | None:
        """Return the configured token."""
        return self.token


class FakeRuntimeContext:
    """Runtime context carrying a signed carrier and capability routing."""

    def __init__(self, carrier: str | None = "signed-token") -> None:
        self.carrier = carrier

    def get_callback_attribution(self):
        from aion.core.runtime.context import ForwardedAttribution
        return ForwardedAttribution(self.carrier) if self.carrier else None

    def get_environment(self) -> SimpleNamespace:
        """Return a fake environment."""
        return SimpleNamespace(id="env-id", daemon_agent_identity_id="daemon-id")

    def get_distribution(self) -> SimpleNamespace:
        """Return a fake incoming distribution."""
        return SimpleNamespace(id="distribution-id")

    def get_usage_attribution(self) -> str | None:
        """Return the configured request-scoped attribution carrier."""
        return self.carrier


def test_endpoint_returns_langchain_multi_server_config() -> None:
    endpoint = AionMcpEndpoint(
        name="aion_metatools",
        url="https://api.example.com/mcp/capabilities/mcp.aion.metatools",
        headers={"Authorization": "Bearer jwt-token"},
    )

    assert endpoint.as_langchain_config() == {
        "transport": streamable_http_transport(),
        "url": "https://api.example.com/mcp/capabilities/mcp.aion.metatools",
        "headers": {"Authorization": "Bearer jwt-token"},
        "httpx_client_factory": aion_mcp_http_client,
    }
    assert endpoint.as_multi_server_config() == {
        "aion_metatools": endpoint.as_langchain_config()
    }


@pytest.mark.parametrize(
    ("release", "transport", "config_transport"),
    [
        # langchain-mcp-adapters 0.1.11 to 0.1.14 know streamable HTTP only as
        # "streamable_http" and refuse a config that calls it anything else.
        ((0, 1), "http", "streamable_http"),
        ((0, 1), "streamable-http", "streamable_http"),
        ((0, 1), "streamable_http", "streamable_http"),
        ((0, 1), "sse", "sse"),
        # From 0.2.0 on the adapter takes all three names: the config keeps the endpoint's.
        ((0, 2), "http", "http"),
        ((0, 3), "http", "http"),
        ((0, 3), "streamable-http", "streamable-http"),
        ((1, 0), "http", "http"),
        # Without the adapter installed there is no release to spell the name for.
        (None, "http", "http"),
    ],
)
def test_langchain_config_names_streamable_http_as_the_installed_adapter_accepts(
    monkeypatch: pytest.MonkeyPatch,
    release: tuple[int, int] | None,
    transport: str,
    config_transport: str,
) -> None:
    monkeypatch.setattr(endpoints, "_langchain_adapters_release", lambda: release)
    endpoint = AionMcpEndpoint(name="docs", url="https://api.example.com/mcp", transport=transport)

    assert endpoint.transport == transport
    assert endpoint.as_langchain_config()["transport"] == config_transport
    assert endpoint.as_multi_server_config()["docs"]["transport"] == config_transport


@pytest.mark.parametrize(
    ("installed", "release"),
    [
        ("0.1.11", (0, 1)),
        ("0.2.0", (0, 2)),
        ("0.3.2", (0, 3)),
        ("0.4.0rc1", (0, 4)),
        ("1.0", (1, 0)),
        ("unknown", None),
        (None, None),
    ],
)
def test_adapter_release_is_read_from_the_installed_metadata(
    monkeypatch: pytest.MonkeyPatch,
    installed: str | None,
    release: tuple[int, int] | None,
) -> None:
    """The release comes from package metadata, which is there even when the adapter cannot import."""

    def installed_version(name: str) -> str:
        assert name == "langchain-mcp-adapters"
        if installed is None:
            raise endpoints.PackageNotFoundError(name)
        return installed

    monkeypatch.setattr(endpoints, "version", installed_version)
    endpoints._langchain_adapters_release.cache_clear()
    try:
        assert endpoints._langchain_adapters_release() == release
    finally:
        endpoints._langchain_adapters_release.cache_clear()


def test_the_installed_adapter_opens_a_session_from_the_langchain_config() -> None:
    """The adapter picks its streamable HTTP session for the config, whatever release is installed."""
    sessions = pytest.importorskip(
        "langchain_mcp_adapters.sessions",
        exc_type=ImportError,
        reason="langchain-mcp-adapters is not installed, or cannot import next to mcp 2",
    )
    endpoint = AionMcpEndpoint(name="docs", url="https://api.example.com/mcp")
    opened = []

    async def connect() -> None:
        async with sessions.create_session(endpoint.as_langchain_config()):
            pass

    @asynccontextmanager
    async def streamable_http_session(**params):
        opened.append(params)
        yield object()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sessions, "_create_streamable_http_session", streamable_http_session)
        asyncio.run(connect())

    assert [params["url"] for params in opened] == ["https://api.example.com/mcp"]
    assert opened[0]["httpx_client_factory"] is aion_mcp_http_client


def test_authorization_headers_require_a_token() -> None:
    with pytest.raises(AionAuthenticationError):
        aion_mcp_authorization_headers(None)


def test_authorization_headers_keep_version_and_signed_carrier() -> None:
    headers = aion_mcp_authorization_headers(
        "jwt-token",
        usage_attribution="signed-token",
    )

    assert headers == {
        "Authorization": "Bearer jwt-token",
        AION_USAGE_ATTRIBUTION_HEADER: "signed-token",
    }


def test_authorization_headers_include_usage_attribution() -> None:
    headers = aion_mcp_authorization_headers(
        "jwt-token",
        usage_attribution="signed-token",
    )

    assert headers == {
        "Authorization": "Bearer jwt-token",
        AION_USAGE_ATTRIBUTION_HEADER: "signed-token",
    }


def test_authorization_headers_do_not_emit_a_selector() -> None:
    headers = aion_mcp_authorization_headers(
        "jwt-token",
        usage_attribution="signed-token",
    )

    assert AION_PRINCIPAL_SELECTOR_HEADER not in headers


def test_metatools_endpoint_uses_async_token_manager() -> None:
    endpoint = asyncio.run(
        aion_mcp_endpoint(
            CapabilityReference.global_mcp(),
            jwt_manager=FakeAsyncTokenManager("jwt-token"),
            usage_attribution="signed-token",
            base_url="https://api.example.com/",
        )
    )

    assert endpoint.name == "aion_metatools"
    assert endpoint.url == (
        "https://api.example.com/mcp/capabilities/mcp.aion.metatools"
    )
    assert endpoint.headers["Authorization"] == "Bearer jwt-token"
    assert (
        AION_PRINCIPAL_SELECTOR_HEADER not in endpoint.headers
    )


def test_metatools_sync_endpoint_uses_sync_token_manager() -> None:
    endpoint = aion_mcp_endpoint_sync(
        CapabilityReference.global_mcp(),
        jwt_manager=FakeSyncTokenManager("jwt-token"),
        base_url="https://api.example.com/",
    )

    assert endpoint.url == (
        "https://api.example.com/mcp/capabilities/mcp.aion.metatools"
    )
    assert endpoint.headers == {"Authorization": "Bearer jwt-token"}


def test_generic_mcp_endpoint_accepts_capability_reference() -> None:
    """Verify the generic SDK entry point builds reference-based MCP URLs."""
    endpoint = aion_mcp_endpoint_sync(
        CapabilityReference.primary_mcp(
            CapabilitySubject.distribution("distribution-id")
        ),
        jwt_manager=FakeSyncTokenManager("jwt-token"),
        base_url="https://api.example.com/",
    )

    assert endpoint.name == "aion_distribution_distribution_id_mcp_primary"
    assert endpoint.url == "https://api.example.com/distributions/distribution-id/mcp"


def test_generic_mcp_endpoint_accepts_keyed_system_reference() -> None:
    """Verify subjectless keyed MCP references address system capabilities."""
    endpoint = aion_mcp_endpoint_sync(
        CapabilityReference.global_mcp(
            key=AION_METATOOLS_MCP_CAPABILITY_KEY
        ),
        jwt_manager=FakeSyncTokenManager("jwt-token"),
        base_url="https://api.example.com/",
    )

    assert endpoint.name == "aion_metatools"
    assert endpoint.url == (
        "https://api.example.com/mcp/capabilities/mcp.aion.metatools"
    )


def test_generic_mcp_endpoint_rejects_non_mcp_references() -> None:
    """Verify A2A references cannot be used as MCP server endpoints."""
    with pytest.raises(ValueError, match="MCP capability reference"):
        aion_mcp_endpoint_sync(
            CapabilityReference(
                kind=CapabilityKind.A2A_ENDPOINT,
                subject=CapabilitySubject.distribution("distribution-id"),
            ),
            jwt_manager=FakeSyncTokenManager("jwt-token"),
            base_url="https://api.example.com/",
        )


def test_generic_mcp_endpoint_addresses_distribution_capability() -> None:
    distribution_id = UUID("11111111-1111-1111-1111-111111111111")

    endpoint = asyncio.run(
        aion_mcp_endpoint(
            CapabilityReference.mcp(
                CapabilitySubject.distribution(str(distribution_id)),
                key="mcp.twitter.distribution",
            ),
            jwt_manager=FakeAsyncTokenManager("jwt-token"),
            base_url="https://api.example.com",
            name="twitter_distribution",
        )
    )

    assert endpoint.name == "twitter_distribution"
    assert endpoint.url == (
        "https://api.example.com/distributions/"
        "11111111-1111-1111-1111-111111111111"
        "/mcp/capabilities/mcp.twitter.distribution"
    )
    assert endpoint.headers == {"Authorization": "Bearer jwt-token"}


def test_generic_mcp_sync_endpoint_accepts_custom_name() -> None:
    endpoint = aion_mcp_endpoint_sync(
        CapabilityReference.mcp(
            CapabilitySubject.distribution("distribution-id"),
            key="custom/key",
        ),
        jwt_manager=FakeSyncTokenManager("jwt-token"),
        base_url="https://api.example.com",
        name="custom_distribution",
    )

    assert endpoint.name == "custom_distribution"
    assert endpoint.url == (
        "https://api.example.com/distributions/distribution-id/"
        "mcp/capabilities/custom%2Fkey"
    )


def test_generic_mcp_sync_endpoint_addresses_environment_capability() -> None:
    endpoint = aion_mcp_endpoint_sync(
        CapabilityReference.mcp(
            CapabilitySubject.environment("env-id"),
            key="mcp.twitter.distribution",
        ),
        jwt_manager=FakeSyncTokenManager("jwt-token"),
        usage_attribution="signed-token",
        base_url="https://api.example.com",
        name="runtime_twitter",
    )

    assert endpoint.name == "runtime_twitter"
    assert endpoint.url == (
        "https://api.example.com/environments/env-id/"
        "mcp/capabilities/mcp.twitter.distribution"
    )
    assert endpoint.headers == {
        "Authorization": "Bearer jwt-token",
        AION_USAGE_ATTRIBUTION_HEADER: "signed-token",
    }


def test_runtime_context_sync_endpoints_use_global_reference_and_capability() -> None:
    endpoints = aion_runtime_context_mcp_endpoints_sync(
        FakeRuntimeContext(),
        capability_references=[CapabilityReference.global_mcp()],
        runtime_capability_references=[
            RuntimeCapabilityReference.mcp(key="mcp.twitter.distribution")
        ],
        jwt_manager=FakeSyncTokenManager("jwt-token"),
        base_url="https://api.example.com",
    )

    assert [endpoint.name for endpoint in endpoints] == [
        "aion_metatools",
        "aion_environment_env_id_mcp_twitter_distribution",
    ]
    assert [endpoint.url for endpoint in endpoints] == [
        "https://api.example.com/mcp/capabilities/mcp.aion.metatools",
        "https://api.example.com/environments/env-id/"
        "mcp/capabilities/mcp.twitter.distribution",
    ]
    assert all(
        AION_PRINCIPAL_SELECTOR_HEADER not in endpoint.headers
        for endpoint in endpoints
    )
    assert all(
        endpoint.headers[AION_USAGE_ATTRIBUTION_HEADER] == "signed-token"
        for endpoint in endpoints
    )


def test_runtime_context_sync_endpoints_accept_explicit_references() -> None:
    """Verify callers can address primary capabilities on arbitrary subjects."""
    endpoints = aion_runtime_context_mcp_endpoints_sync(
        FakeRuntimeContext(),
        capability_references=[
            CapabilityReference.primary_mcp(
                CapabilitySubject.distribution("distribution-id")
            )
        ],
        jwt_manager=FakeSyncTokenManager("jwt-token"),
        base_url="https://api.example.com",
    )

    assert [endpoint.name for endpoint in endpoints] == [
        "aion_distribution_distribution_id_mcp_primary"
    ]
    assert [endpoint.url for endpoint in endpoints] == [
        "https://api.example.com/distributions/distribution-id/mcp"
    ]


def test_runtime_context_sync_endpoints_resolve_runtime_references() -> None:
    """Verify runtime templates resolve subjects after context is available."""
    endpoints = aion_runtime_context_mcp_endpoints_sync(
        FakeRuntimeContext(),
        capability_references=[CapabilityReference.global_mcp()],
        runtime_capability_references=[
            RuntimeCapabilityReference.primary_mcp(
                CapabilitySubjectSource.INCOMING_DISTRIBUTION
            )
        ],
        jwt_manager=FakeSyncTokenManager("jwt-token"),
        base_url="https://api.example.com",
    )

    assert [endpoint.name for endpoint in endpoints] == [
        "aion_metatools",
        "aion_distribution_distribution_id_mcp_primary",
    ]
    assert [endpoint.url for endpoint in endpoints] == [
        "https://api.example.com/mcp/capabilities/mcp.aion.metatools",
        "https://api.example.com/distributions/distribution-id/mcp",
    ]


@pytest.mark.parametrize("carrier", [None, "signed-token"])
@pytest.mark.parametrize("synchronous", [False, True])
def test_destination_does_not_select_callback_authority(
    monkeypatch, carrier, synchronous,
) -> None:
    """MCP routing never replaces request attribution or deployment fallback."""
    context = FakeRuntimeContext(carrier)
    monkeypatch.setattr(
        "aion.api.callback_attribution.get_aion_runtime_context", lambda: context,
    )
    reference = CapabilityReference.mcp(
        CapabilitySubject.environment("target-environment"), key="mcp.tools",
    )
    if synchronous:
        endpoint = aion_mcp_endpoint_sync(
            reference, jwt_manager=FakeSyncTokenManager("deployment-token"),
        )
    else:
        endpoint = asyncio.run(aion_mcp_endpoint(
            reference, jwt_manager=FakeAsyncTokenManager("deployment-token"),
        ))
    expected = {"Authorization": "Bearer deployment-token"}
    if carrier:
        expected[AION_USAGE_ATTRIBUTION_HEADER] = carrier
    assert endpoint.headers == expected
    assert "/environments/target-environment/" in endpoint.url
