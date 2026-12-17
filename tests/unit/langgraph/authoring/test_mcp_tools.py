"""Tests for LangGraph MCP bindings."""

from __future__ import annotations

import importlib.abc
import sys
from types import SimpleNamespace

import pytest

from aion.api.control_plane import (
    AION_PRINCIPAL_SELECTOR_HEADER,
    CapabilityReference,
    CapabilitySubjectSource,
    CapabilitySubject,
    RuntimeCapabilityReference,
)
from aion.core.exceptions import MissingOptionalDependency
from aion.langgraph.authoring.mcp import (
    AionLangGraphMcpResolver,
    aion_langgraph_mcp_client,
    aion_langgraph_mcp_server_config,
    aion_langgraph_mcp_server_config_sync,
    load_aion_mcp_tools,
)
from tests.unit.support.mcp import streamable_http_transport


class FakeAsyncTokenManager:
    """Async token manager that returns a fixed token."""

    async def get_token(self) -> str:
        """Return the configured token."""
        return "jwt-token"


class FakeSyncTokenManager:
    """Synchronous token manager that returns a fixed token."""

    def get_token_sync(self) -> str:
        """Return the configured token."""
        return "jwt-token"


class FakeRuntimeContext:
    """Runtime context carrying a signed carrier and capability routing."""

    def get_callback_attribution(self):
        from aion.core.runtime.context import ForwardedAttribution
        return ForwardedAttribution("signed-token")

    def get_environment(self) -> SimpleNamespace:
        """Return a fake environment."""
        return SimpleNamespace(id="env-id")

    def get_distribution(self) -> SimpleNamespace:
        """Return a fake incoming distribution."""
        return SimpleNamespace(id="distribution-id")

    def get_usage_attribution(self) -> None:
        """Return no request-scoped attribution for this generic fixture."""
        return None


def test_langgraph_mcp_server_config_sync_uses_runtime_context() -> None:
    """Verify LangGraph config includes control-plane and capability endpoints."""
    config = aion_langgraph_mcp_server_config_sync(
        FakeRuntimeContext(),
        capability_references=[CapabilityReference.global_mcp()],
        runtime_capability_references=[
            RuntimeCapabilityReference.mcp(key="mcp.twitter.distribution")
        ],
        jwt_manager=FakeSyncTokenManager(),
        base_url="https://api.example.test",
    )

    assert set(config.keys()) == {
        "aion_metatools",
        "aion_environment_env_id_mcp_twitter_distribution",
    }
    assert config["aion_metatools"]["url"] == (
        "https://api.example.test/mcp/capabilities/mcp.aion.metatools"
    )
    capability = config["aion_environment_env_id_mcp_twitter_distribution"]
    assert capability["transport"] == streamable_http_transport()
    assert capability["url"] == (
        "https://api.example.test/environments/env-id/"
        "mcp/capabilities/mcp.twitter.distribution"
    )
    assert (
        AION_PRINCIPAL_SELECTOR_HEADER not in capability["headers"]
    )


def test_langgraph_mcp_server_config_sync_accepts_references() -> None:
    """Verify LangGraph bindings support explicit capability references."""
    config = aion_langgraph_mcp_server_config_sync(
        None,
        capability_references=[
            CapabilityReference.primary_mcp(
                CapabilitySubject.distribution("distribution-id")
            )
        ],
        jwt_manager=FakeSyncTokenManager(),
        base_url="https://api.example.test",
    )

    assert set(config.keys()) == {
        "aion_distribution_distribution_id_mcp_primary"
    }
    assert (
        config["aion_distribution_distribution_id_mcp_primary"]["url"]
        == "https://api.example.test/distributions/distribution-id/mcp"
    )


def test_langgraph_mcp_server_config_sync_resolves_runtime_references() -> None:
    """Verify LangGraph bindings can derive capability subjects at runtime."""
    config = aion_langgraph_mcp_server_config_sync(
        FakeRuntimeContext(),
        capability_references=[CapabilityReference.global_mcp()],
        runtime_capability_references=[
            RuntimeCapabilityReference.primary_mcp(
                CapabilitySubjectSource.INCOMING_DISTRIBUTION
            )
        ],
        jwt_manager=FakeSyncTokenManager(),
        base_url="https://api.example.test",
    )

    assert set(config.keys()) == {
        "aion_metatools",
        "aion_distribution_distribution_id_mcp_primary",
    }


async def test_langgraph_mcp_server_config_resolves_the_same_servers_as_the_sync_one() -> None:
    """The async config reads the token from an async manager and names the same servers at the same addresses."""
    references = dict(
        capability_references=[CapabilityReference.global_mcp()],
        runtime_capability_references=[RuntimeCapabilityReference.mcp(key="mcp.twitter.distribution")],
        base_url="https://api.example.test",
    )

    config = await aion_langgraph_mcp_server_config(
        FakeRuntimeContext(), jwt_manager=FakeAsyncTokenManager(), **references
    )
    sync_config = aion_langgraph_mcp_server_config_sync(
        FakeRuntimeContext(), jwt_manager=FakeSyncTokenManager(), **references
    )

    assert {name: server["url"] for name, server in config.items()} == {
        name: server["url"] for name, server in sync_config.items()
    }
    assert config["aion_environment_env_id_mcp_twitter_distribution"]["transport"] == streamable_http_transport()


class TestAionLangGraphMcpResolver:
    """The resolver holds the references once and resolves them for each runtime context it is given."""

    @staticmethod
    def resolver() -> AionLangGraphMcpResolver:
        return AionLangGraphMcpResolver(
            capability_references=(CapabilityReference.global_mcp(),),
            runtime_capability_references=(
                RuntimeCapabilityReference.primary_mcp(CapabilitySubjectSource.INCOMING_DISTRIBUTION),
            ),
            base_url="https://api.example.test",
            jwt_manager=FakeAsyncTokenManager(),
            sync_jwt_manager=FakeSyncTokenManager(),
        )

    EXPECTED_SERVERS = {
        "aion_metatools": "https://api.example.test/mcp/capabilities/mcp.aion.metatools",
        "aion_distribution_distribution_id_mcp_primary": "https://api.example.test/distributions/distribution-id/mcp",
    }

    async def test_server_config_resolves_the_runtime_references_against_the_context(self) -> None:
        config = await self.resolver().server_config(FakeRuntimeContext())

        assert {name: server["url"] for name, server in config.items()} == self.EXPECTED_SERVERS

    def test_server_config_sync_resolves_the_same_servers(self) -> None:
        config = self.resolver().server_config_sync(FakeRuntimeContext())

        assert {name: server["url"] for name, server in config.items()} == self.EXPECTED_SERVERS

    async def test_load_tools_gives_the_client_the_resolved_config_and_returns_its_tools(self) -> None:
        captured = {}

        class FakeClient:
            def __init__(self, config):
                captured["config"] = config

            async def get_tools(self):
                return ["tool-a"]

        tools = await self.resolver().load_tools(FakeRuntimeContext(), client_factory=FakeClient)

        assert tools == ["tool-a"]
        assert {name: server["url"] for name, server in captured["config"].items()} == self.EXPECTED_SERVERS

    def test_client_is_built_by_the_factory_from_the_resolved_config(self) -> None:
        client = self.resolver().client(FakeRuntimeContext(), client_factory=lambda config: config)

        assert {name: server["url"] for name, server in client.items()} == self.EXPECTED_SERVERS


async def test_load_aion_mcp_tools_uses_client_factory() -> None:
    """Verify LangGraph tool loading delegates to MultiServerMCPClient shape."""
    captured = {}

    class FakeClient:
        def __init__(self, config):
            captured["config"] = config

        async def get_tools(self):
            return ["tool-a", "tool-b"]

    tools = await load_aion_mcp_tools(
        FakeRuntimeContext(),
        capability_references=[CapabilityReference.global_mcp()],
        runtime_capability_references=[
            RuntimeCapabilityReference.mcp(key="mcp.twitter.distribution")
        ],
        jwt_manager=FakeAsyncTokenManager(),
        base_url="https://api.example.test",
        client_factory=FakeClient,
    )

    assert tools == ["tool-a", "tool-b"]
    assert "aion_metatools" in captured["config"]


class _Uninstalled(importlib.abc.MetaPathFinder):
    """Import finder that reports a package as not installed."""

    def __init__(self, package: str) -> None:
        self.package = package

    def find_spec(self, fullname, path=None, target=None):
        if fullname == self.package or fullname.startswith(f"{self.package}."):
            raise ModuleNotFoundError(
                f"No module named {self.package!r}", name=self.package
            )
        return None


def uninstall(monkeypatch: pytest.MonkeyPatch, package: str) -> None:
    """Make ``package`` import as if it were not installed, for one test."""
    for name in [n for n in sys.modules if n == package or n.startswith(f"{package}.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [_Uninstalled(package), *sys.meta_path])


async def test_load_aion_mcp_tools_names_both_failures_when_no_mcp_library_imports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify the error shows why each MCP library failed and what to install."""
    monkeypatch.setitem(sys.modules, "langchain_mcp_adapters.client", None)
    monkeypatch.setitem(sys.modules, "langchain.mcp", None)

    with pytest.raises(MissingOptionalDependency) as raised:
        await load_aion_mcp_tools(
            capability_references=[CapabilityReference.global_mcp()],
            jwt_manager=FakeAsyncTokenManager(),
            base_url="https://api.example.test",
        )

    message = str(raised.value)
    assert "langchain-mcp-adapters: import of langchain_mcp_adapters.client" in message
    assert "langchain.mcp: import of langchain.mcp" in message
    assert 'pip install "langchain[mcp]>=1.4"  # mcp 2' in message


async def test_load_aion_mcp_tools_asks_for_the_extra_without_the_adapters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify a missing LangGraph extra is reported as one."""
    uninstall(monkeypatch, "langchain_mcp_adapters")
    monkeypatch.setitem(sys.modules, "langchain.mcp", None)

    with pytest.raises(MissingOptionalDependency) as raised:
        await load_aion_mcp_tools(
            capability_references=[CapabilityReference.global_mcp()],
            jwt_manager=FakeAsyncTokenManager(),
            base_url="https://api.example.test",
        )

    assert 'pip install "aionto-sdk[langgraph-authoring]"' in str(raised.value)


def test_mcp_client_points_to_load_aion_mcp_tools_when_the_adapters_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify the adapter-only client explains the mcp 2 alternative."""
    monkeypatch.setitem(sys.modules, "langchain_mcp_adapters.client", None)

    with pytest.raises(MissingOptionalDependency) as raised:
        aion_langgraph_mcp_client(
            capability_references=[CapabilityReference.global_mcp()],
            jwt_manager=FakeSyncTokenManager(),
            base_url="https://api.example.test",
        )

    message = str(raised.value)
    assert "MultiServerMCPClient needs langchain-mcp-adapters" in message
    assert "load_aion_mcp_tools loads the tools through langchain.mcp" in message
