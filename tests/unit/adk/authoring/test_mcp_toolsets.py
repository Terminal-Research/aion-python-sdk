"""Tests for Google ADK MCP bindings."""

from __future__ import annotations

import asyncio
import sys
from types import ModuleType, SimpleNamespace

import pytest

from aion.api.control_plane import (
    CapabilityReference,
    CapabilitySubject,
    CapabilitySubjectSource,
    RuntimeCapabilityReference,
)
from aion.adk.authoring.mcp import (
    aion_adk_mcp_toolset,
    aion_adk_mcp_toolsets_sync,
    default_adk_runtime_context,
)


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


def install_fake_google_adk(monkeypatch):
    """Install minimal Google ADK modules for lazy-import tests."""
    google = ModuleType("google")
    google_adk = ModuleType("google.adk")
    tools = ModuleType("google.adk.tools")
    base_toolset = ModuleType("google.adk.tools.base_toolset")
    mcp_tool = ModuleType("google.adk.tools.mcp_tool")
    mcp_toolset = ModuleType("google.adk.tools.mcp_tool.mcp_toolset")
    session_manager = ModuleType("google.adk.tools.mcp_tool.mcp_session_manager")

    class BaseToolset:
        pass

    class StreamableHTTPConnectionParams:
        def __init__(self, *, url, headers, httpx_client_factory=None):
            self.url = url
            self.headers = headers
            self.httpx_client_factory = httpx_client_factory

    class McpToolset:
        def __init__(
            self,
            *,
            connection_params,
            tool_filter,
            tool_name_prefix,
            require_confirmation,
        ):
            self.connection_params = connection_params
            self.tool_filter = tool_filter
            self.tool_name_prefix = tool_name_prefix
            self.require_confirmation = require_confirmation

        async def get_tools(self, readonly_context=None):
            return [f"tool:{self.connection_params.url}"]

        async def close(self):
            self.closed = True

    base_toolset.BaseToolset = BaseToolset
    session_manager.StreamableHTTPConnectionParams = StreamableHTTPConnectionParams
    mcp_toolset.McpToolset = McpToolset
    mcp_tool.mcp_toolset = mcp_toolset
    mcp_tool.mcp_session_manager = session_manager

    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.adk", google_adk)
    monkeypatch.setitem(sys.modules, "google.adk.tools", tools)
    monkeypatch.setitem(sys.modules, "google.adk.tools.base_toolset", base_toolset)
    monkeypatch.setitem(sys.modules, "google.adk.tools.mcp_tool", mcp_tool)
    monkeypatch.setitem(
        sys.modules,
        "google.adk.tools.mcp_tool.mcp_toolset",
        mcp_toolset,
    )
    monkeypatch.setitem(
        sys.modules,
        "google.adk.tools.mcp_tool.mcp_session_manager",
        session_manager,
    )


def test_default_adk_runtime_context_reads_state() -> None:
    """Verify default context provider reads common ADK state keys."""
    runtime_context = FakeRuntimeContext()
    readonly_context = SimpleNamespace(state={"aion_runtime_context": runtime_context})

    assert default_adk_runtime_context(readonly_context) is runtime_context


def test_google_adk_mcp_import_smoke() -> None:
    """Verify adapter imports match installed google-adk when available."""
    pytest.importorskip("google.adk.tools.mcp_tool.mcp_toolset")
    pytest.importorskip("google.adk.tools.mcp_tool.mcp_session_manager")

    from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
    from google.adk.tools.mcp_tool.mcp_session_manager import (
        StreamableHTTPConnectionParams,
    )

    assert McpToolset is not None
    assert StreamableHTTPConnectionParams is not None


def test_aion_adk_mcp_toolsets_sync_create_remote_toolsets(monkeypatch) -> None:
    """Verify direct ADK MCP toolsets use streamable HTTP endpoint params."""
    install_fake_google_adk(monkeypatch)

    toolsets = aion_adk_mcp_toolsets_sync(
        FakeRuntimeContext(),
        capability_references=[CapabilityReference.global_mcp()],
        runtime_capability_references=[
            RuntimeCapabilityReference.mcp(key="mcp.twitter.distribution")
        ],
        jwt_manager=FakeSyncTokenManager(),
        base_url="https://api.example.test",
    )

    assert [toolset.connection_params.url for toolset in toolsets] == [
        "https://api.example.test/mcp/capabilities/mcp.aion.metatools",
        "https://api.example.test/environments/env-id/"
        "mcp/capabilities/mcp.twitter.distribution",
    ]
    assert toolsets[0].connection_params.headers["Authorization"] == "Bearer jwt-token"


def test_aion_adk_mcp_toolsets_sync_accepts_references(monkeypatch) -> None:
    """Verify direct ADK MCP toolsets support capability references."""
    install_fake_google_adk(monkeypatch)

    toolsets = aion_adk_mcp_toolsets_sync(
        None,
        capability_references=[
            CapabilityReference.primary_mcp(
                CapabilitySubject.distribution("distribution-id")
            )
        ],
        jwt_manager=FakeSyncTokenManager(),
        base_url="https://api.example.test",
    )

    assert [toolset.connection_params.url for toolset in toolsets] == [
        "https://api.example.test/distributions/distribution-id/mcp"
    ]


def test_aion_adk_mcp_toolset_resolves_tools_at_runtime(monkeypatch) -> None:
    """Verify the custom ADK BaseToolset resolves endpoint tools dynamically."""
    install_fake_google_adk(monkeypatch)
    readonly_context = SimpleNamespace(
        state={"aion_runtime_context": FakeRuntimeContext()}
    )

    toolset = aion_adk_mcp_toolset(
        capability_references=[CapabilityReference.global_mcp()],
        runtime_capability_references=[
            RuntimeCapabilityReference.mcp(key="mcp.twitter.distribution"),
            RuntimeCapabilityReference.primary_mcp(
                CapabilitySubjectSource.INCOMING_DISTRIBUTION
            )
        ],
        jwt_manager=FakeAsyncTokenManager(),
        base_url="https://api.example.test",
    )
    tools = asyncio.run(toolset.get_tools(readonly_context))

    assert tools == [
        "tool:https://api.example.test/mcp/capabilities/mcp.aion.metatools",
        "tool:https://api.example.test/environments/env-id/"
        "mcp/capabilities/mcp.twitter.distribution",
        "tool:https://api.example.test/distributions/distribution-id/mcp",
    ]


def test_default_adk_runtime_context_reads_the_invocation_of_a_real_readonly_context() -> None:
    """What ADK hands ``BaseToolset.get_tools`` on a server: a ``ReadonlyContext`` over the invocation.

    The server keeps the runtime context on the invocation context, not in
    session state, and ``ReadonlyContext`` exposes neither as an attribute.
    """
    from google.adk.agents.readonly_context import ReadonlyContext

    runtime_context = object()
    invocation = SimpleNamespace(aion_runtime_context=runtime_context, session=SimpleNamespace(state={}))

    assert default_adk_runtime_context(ReadonlyContext(invocation)) is runtime_context


def test_default_adk_runtime_context_falls_back_to_the_turn_running_here(monkeypatch) -> None:
    """A context object that carries nothing still resolves inside a turn: the server installed the turn's context."""
    from aion.core.runtime.context.registry import AionRuntimeContextRegistry

    runtime_context = object()
    monkeypatch.setattr(AionRuntimeContextRegistry, "get_current_context", classmethod(lambda cls: runtime_context))

    assert default_adk_runtime_context(SimpleNamespace()) is runtime_context


def test_an_llm_agent_gets_the_tools_of_aion_adk_mcp_toolset(monkeypatch) -> None:
    """``LlmAgent`` collects a toolset's tools through ``BaseToolset.get_tools_with_prefix``.

    That method reads the fields ``BaseToolset.__init__`` sets, so the toolset
    has to be a fully initialised ``BaseToolset``. Only the MCP connection is
    stood in for: the endpoints resolve as on a server, and ADK is the real one.
    """
    from google.adk.agents import LlmAgent
    from google.adk.agents.readonly_context import ReadonlyContext
    from google.adk.tools import FunctionTool

    from aion.adk.authoring.mcp import toolsets

    def lookup(query: str) -> str:
        """Look something up."""
        return query

    class EndpointToolset:
        async def get_tools(self, readonly_context=None):
            return [FunctionTool(lookup)]

    monkeypatch.setattr(toolsets, "_adk_mcp_toolset_from_endpoint", lambda endpoint, **options: EndpointToolset())
    toolset = aion_adk_mcp_toolset(
        capability_references=[CapabilityReference.global_mcp()],
        jwt_manager=FakeAsyncTokenManager(),
        base_url="https://api.example.test",
    )
    agent = LlmAgent(name="agent", model="gemini-2.0-flash", tools=[toolset])
    invocation = SimpleNamespace(
        invocation_id="invocation-1",
        aion_runtime_context=FakeRuntimeContext(),
        session=SimpleNamespace(state={}),
    )

    tools = asyncio.run(agent.canonical_tools(ReadonlyContext(invocation)))

    assert [tool.name for tool in tools] == ["lookup"]


async def test_adk_reuses_the_toolset_without_caching_a_turn_trace(monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider

    install_fake_google_adk(monkeypatch)
    tracer = TracerProvider().get_tracer(__name__)
    toolset = aion_adk_mcp_toolset(
        capability_references=[CapabilityReference.global_mcp()],
        jwt_manager=FakeAsyncTokenManager(),
        base_url="https://api.example.test",
    )
    for name in ("first", "second"):
        with tracer.start_as_current_span(name):
            await toolset.get_tools()

    cached, = toolset._toolsets.values()
    assert cached.connection_params.headers == {"Authorization": "Bearer jwt-token"}
    await toolset.close()
