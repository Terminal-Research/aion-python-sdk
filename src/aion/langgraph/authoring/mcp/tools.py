"""LangGraph helpers for loading Aion MCP tools at runtime.

LangChain reaches MCP servers through one of two libraries, and which one an
environment can import depends on the ``mcp`` release installed:

* ``langchain-mcp-adapters`` (``MultiServerMCPClient``) works with mcp below 2.
  The LangGraph extras install it. Importing it next to mcp 2 fails.
* ``langchain.mcp`` (``MCPAdapter``), in langchain 1.4 and later with the
  ``mcp`` extra, is built on FastMCP and requires mcp 2.

:func:`load_aion_mcp_tools` uses whichever of the two imports, so a project may
hold either mcp generation. The client and config helpers return
``MultiServerMCPClient`` objects and configuration, so they need
``langchain-mcp-adapters`` and therefore mcp below 2.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Any, Callable

from aion.api.control_plane import (
    CapabilityReference,
    RuntimeCapabilityReference,
)
from aion.api.callback_errors import reraise_callback_error
from aion.core.utils.hints import format_hint
from aion.core.utils.optional_deps import (
    MissingOptionalDependency,
    missing_extra_error,
)
from aion.mcp import (
    AionMcpEndpoint,
    aion_mcp_endpoint,
    aion_mcp_endpoint_sync,
    aion_runtime_context_mcp_endpoints,
    aion_runtime_context_mcp_endpoints_sync,
)
from aion.mcp._selection import _SelectionCache
from ._binding import _middleware, _tool, _unique
from aion.mcp._session import InvocationSession, session_setup

if TYPE_CHECKING:
    from aion.core.runtime.context.models import AionRuntimeContext

ClientFactory = Callable[[dict[str, dict[str, Any]]], Any]
"""Factory that creates a LangChain MCP client from server config."""

_FEATURE = "Aion LangGraph MCP helpers"
_EXTRA = "langgraph-authoring"


@dataclass(frozen=True)
class AionLangGraphMcpResolver:
    """Resolve MCP tools for each model decision and its corresponding tool calls.

    Construct once per graph. Repeated nearest loads within a server invocation
    share the selected definitions. Keep returned tools within that invocation.
    """

    capability_references: tuple[CapabilityReference, ...] = field(
        default_factory=tuple
    )
    """Explicit MCP references to load, including global control plane."""
    runtime_capability_references: tuple[
        RuntimeCapabilityReference, ...
    ] = field(
        default_factory=tuple
    )
    """MCP reference templates resolved after runtime context is available."""
    base_url: str | None = None
    """Optional Aion API base URL. Defaults to ``AION_API_HOST``."""
    jwt_manager: Any | None = None
    """Optional async JWT manager used by async tool loading."""
    sync_jwt_manager: Any | None = None
    """Optional synchronous JWT manager used by sync client construction."""

    @cached_property
    def _cache(self):
        return _SelectionCache()

    def middleware(self):
        """Add tools to async create_agent on LangChain 1.2.7 or later and dispatch its calls.

        Returns:
            Agent middleware that preserves static tools and requires a fresh decision on resume.
        """
        return _middleware(self)

    async def close(self) -> None:
        """Release reusable MCP selections after the graph stops accepting turns."""
        await self._cache.close()

    async def server_config(
        self,
        context: AionRuntimeContext | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return a ``MultiServerMCPClient`` config for the runtime context.

        Args:
            context: Optional Aion runtime context. Required when runtime
                capability references are configured.

        Returns:
            A LangChain MCP adapter server configuration.
        """
        return await aion_langgraph_mcp_server_config(
            context,
            capability_references=self.capability_references,
            runtime_capability_references=self.runtime_capability_references,
            jwt_manager=self.jwt_manager,
            base_url=self.base_url,
        )

    def server_config_sync(
        self,
        context: AionRuntimeContext | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return a synchronous ``MultiServerMCPClient`` config.

        Args:
            context: Optional Aion runtime context. Required when runtime
                capability references are configured.

        Returns:
            A LangChain MCP adapter server configuration.
        """
        return aion_langgraph_mcp_server_config_sync(
            context,
            capability_references=self.capability_references,
            runtime_capability_references=self.runtime_capability_references,
            jwt_manager=self.sync_jwt_manager,
            base_url=self.base_url,
        )

    async def load_tools(
        self,
        context: AionRuntimeContext | None = None,
        *,
        client_factory: ClientFactory | None = None,
        new_decision: bool = False,
    ) -> list[Any]:
        """Load LangChain tools from the resolved Aion MCP endpoints.

        Args:
            context: Optional Aion runtime context. Required when runtime
                capability references are configured.
            client_factory: Optional test or customization hook for creating
                the MCP client from a ``MultiServerMCPClient`` config. A custom
                factory's nearest tools are scoped to one invocation.
            new_decision: Set only before asking the model to choose tools.
                Allows replacing an invalidated or incompatible nearest
                selection. Leave unset when dispatching an existing decision.

        Returns:
            LangChain-compatible tools; see :func:`load_aion_mcp_tools` for
            the MCP library that loads them.

        Raises:
            AionCapabilityResolutionError: The previous selection is invalid
                or its inputs changed and dispatch needs a new model decision.
        """
        references = tuple(self.capability_references)
        if any(ref.nearest for ref in references):
            return await _nearest(self._cache, context, references, tuple(self.runtime_capability_references),
                                  self.jwt_manager, self.base_url, client_factory, new_decision=new_decision)
        return await load_aion_mcp_tools(
            context,
            capability_references=self.capability_references,
            runtime_capability_references=self.runtime_capability_references,
            jwt_manager=self.jwt_manager,
            base_url=self.base_url,
            client_factory=client_factory,
        )

    def client(
        self,
        context: AionRuntimeContext | None = None,
        *,
        client_factory: ClientFactory | None = None,
    ) -> Any:
        """Create a ``MultiServerMCPClient`` from synchronous endpoint config.

        Args:
            context: Optional Aion runtime context. Required when runtime
                capability references are configured.
            client_factory: Optional test or customization hook for creating
                the MCP client.

        Returns:
            A LangChain MCP client instance.
        """
        return aion_langgraph_mcp_client(
            context,
            capability_references=self.capability_references,
            runtime_capability_references=self.runtime_capability_references,
            jwt_manager=self.sync_jwt_manager,
            base_url=self.base_url,
            client_factory=client_factory,
        )


async def aion_langgraph_mcp_server_config(
    context: AionRuntimeContext | None = None,
    *,
    capability_references: Iterable[CapabilityReference] = (),
    runtime_capability_references: Iterable[RuntimeCapabilityReference] = (),
    jwt_manager: Any | None = None,
    base_url: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Return LangChain MCP server config for Aion endpoints.

    Args:
        context: Optional Aion runtime context. Required when runtime
            capability references are supplied.
        capability_references: Explicit MCP references to load. Use these when
            addressing primary capabilities or subjects derived from runtime
            data other than the active environment. Include
            ``CapabilityReference.global_mcp()`` when the global metatools MCP
            server should be connected.
        runtime_capability_references: MCP reference templates resolved from
            ``context`` after the runtime subject is known.
        jwt_manager: Optional async JWT manager.
        base_url: Optional Aion API base URL.

    Returns:
        A ``MultiServerMCPClient``-ready server configuration.
    """
    endpoints = await _endpoints(
        context,
        capability_references=capability_references,
        runtime_capability_references=runtime_capability_references,
        jwt_manager=jwt_manager,
        base_url=base_url,
    )
    return _multi_server_config(endpoints)


def aion_langgraph_mcp_server_config_sync(
    context: AionRuntimeContext | None = None,
    *,
    capability_references: Iterable[CapabilityReference] = (),
    runtime_capability_references: Iterable[RuntimeCapabilityReference] = (),
    jwt_manager: Any | None = None,
    base_url: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Return synchronous LangChain MCP server config for Aion endpoints.

    Args:
        context: Optional Aion runtime context. Required when runtime
            capability references are supplied.
        capability_references: Explicit MCP references to load. Use these when
            addressing primary capabilities or subjects derived from runtime
            data other than the active environment. Include
            ``CapabilityReference.global_mcp()`` when the global metatools MCP
            server should be connected.
        runtime_capability_references: MCP reference templates resolved from
            ``context`` after the runtime subject is known.
        jwt_manager: Optional synchronous JWT manager.
        base_url: Optional Aion API base URL.

    Returns:
        A ``MultiServerMCPClient``-ready server configuration.
    """
    endpoints = _endpoints_sync(
        context,
        capability_references=capability_references,
        runtime_capability_references=runtime_capability_references,
        jwt_manager=jwt_manager,
        base_url=base_url,
    )
    return _multi_server_config(endpoints)


def aion_langgraph_mcp_client(
    context: AionRuntimeContext | None = None,
    *,
    capability_references: Iterable[CapabilityReference] = (),
    runtime_capability_references: Iterable[RuntimeCapabilityReference] = (),
    jwt_manager: Any | None = None,
    base_url: str | None = None,
    client_factory: ClientFactory | None = None,
) -> Any:
    """Create a LangChain ``MultiServerMCPClient`` for Aion endpoints.

    The default client's ``session()`` can span turns. Each request uses
    the invoking turn's credentials, attribution and W3C trace. A custom
    client factory manages the sessions it creates. Without compatible MCP 1
    session hooks, the default client warns and opens one session per operation.

    ``MultiServerMCPClient`` comes from ``langchain-mcp-adapters``, which works
    with mcp below 2. With mcp 2 installed, use :func:`load_aion_mcp_tools`,
    which loads the tools through ``langchain.mcp``.

    Args:
        context: Optional Aion runtime context. Required when runtime
            capability references are supplied.
        capability_references: Explicit MCP references to load. Use these when
            addressing primary capabilities or subjects derived from runtime
            data other than the active environment. Include
            ``CapabilityReference.global_mcp()`` when the global metatools MCP
            server should be connected.
        runtime_capability_references: MCP reference templates resolved from
            ``context`` after the runtime subject is known.
        jwt_manager: Optional synchronous JWT manager.
        base_url: Optional Aion API base URL.
        client_factory: Optional test or customization hook for creating the
            MCP client.

    Returns:
        A LangChain MCP client instance.

    Raises:
        MissingOptionalDependency: ``langchain-mcp-adapters`` is not installed,
            or fails to import, as it does next to mcp 2.
    """
    config = aion_langgraph_mcp_server_config_sync(
        context,
        capability_references=capability_references,
        runtime_capability_references=runtime_capability_references,
        jwt_manager=jwt_manager,
        base_url=base_url,
    )
    factory = client_factory or _default_multi_server_client
    return factory(config)


async def load_aion_mcp_tools(
    context: AionRuntimeContext | None = None,
    *,
    capability_references: Iterable[CapabilityReference] = (),
    runtime_capability_references: Iterable[RuntimeCapabilityReference] = (),
    jwt_manager: Any | None = None,
    base_url: str | None = None,
    client_factory: ClientFactory | None = None,
) -> list[Any]:
    """Load LangChain tools from Aion MCP endpoints.

    Nearest references return a guarded snapshot. Use a reusable
    ``AionLangGraphMcpResolver`` to switch and reuse definitions across turns.

    The tools come from ``langchain-mcp-adapters``' ``MultiServerMCPClient``
    when it imports (mcp below 2), and otherwise from ``langchain.mcp``'s
    ``MCPAdapter`` (langchain 1.4 or later with mcp 2). Both connect through
    :func:`aion.mcp.endpoints.aion_mcp_http_client`, so a missing daemon
    identity raises :class:`aion.core.exceptions.AionDaemonIdentityRequired`
    either way.

    Args:
        context: Optional Aion runtime context. Required when runtime
            capability references are supplied.
        capability_references: Explicit MCP references to load. Use these when
            addressing primary capabilities or subjects derived from runtime
            data other than the active environment. Include
            ``CapabilityReference.global_mcp()`` when the global metatools MCP
            server should be connected.
        runtime_capability_references: MCP reference templates resolved from
            ``context`` after the runtime subject is known.
        jwt_manager: Optional async JWT manager.
        base_url: Optional Aion API base URL.
        client_factory: Optional test or customization hook for creating the
            MCP client from a ``MultiServerMCPClient`` config. When given, it
            is used whichever MCP library is installed.

    Returns:
        LangChain-compatible tools.

    Raises:
        MissingOptionalDependency: Neither MCP library imports. The message
            names each import failure and what to install.
    """
    references = tuple(capability_references)
    if any(ref.nearest for ref in references):
        return await _nearest(_SelectionCache(), context, references, tuple(runtime_capability_references),
                              jwt_manager, base_url, client_factory)
    endpoints = await _endpoints(
        context,
        capability_references=references,
        runtime_capability_references=runtime_capability_references,
        jwt_manager=jwt_manager,
        base_url=base_url,
    )
    return await _discover(endpoints, client_factory)


async def _nearest(cache, context, references, templates, manager, base_url, client_factory, *, new_decision=False):
    async def load(endpoints, resources):
        return _unique(await _discover(endpoints, client_factory))

    # A custom client can build user-specific schemas and implementations.
    binding = await cache.select(context, references, templates, manager, base_url, load,
                                 request_dependency=client_factory, new_decision=new_decision)
    return [_tool(tool, binding) for tool in binding.entry.tools]


async def _discover(endpoints, client_factory):
    if client_factory is not None:
        return await _get_tools(client_factory(_multi_server_config(endpoints)))
    try:
        from langchain_mcp_adapters.client import MultiServerMCPClient
    except ImportError as adapters_error:
        return await _load_tools_with_langchain_mcp(endpoints, adapters_error)
    return await _get_tools(MultiServerMCPClient(_multi_server_config(endpoints)))


async def _get_tools(client: Any) -> list[Any]:
    try:
        return await client.get_tools()
    except Exception as error:
        reraise_callback_error(error)
        raise


async def _load_tools_with_langchain_mcp(
    endpoints: list[AionMcpEndpoint],
    adapters_error: ImportError,
) -> list[Any]:
    """Load tools through ``langchain.mcp``, the MCP library for mcp 2.

    Each endpoint becomes a FastMCP client over streamable HTTP with the same
    URL, headers and HTTP client the ``MultiServerMCPClient`` config carries,
    and gets an ``MCPAdapter`` of its own. A FastMCP ``ClientGroup`` would
    prefix every tool name with its server's name; one adapter per endpoint
    keeps the names the MCP servers give, as ``MultiServerMCPClient`` does.
    The endpoints load concurrently and their tools follow the endpoint order.
    The tools keep their adapter's client and stay callable after loading.
    """
    try:
        from langchain_core._api import suppress_langchain_beta_warning

        # langchain.mcp warns on import that its API is in beta. The SDK chose
        # the module here, not the agent author, so the warning is not theirs.
        with suppress_langchain_beta_warning():
            from langchain.mcp import MCPAdapter
        from fastmcp import Client
        from fastmcp.client.transports import StreamableHttpTransport
    except ImportError as langchain_mcp_error:
        raise _no_mcp_library_error(
            adapters_error, langchain_mcp_error
        ) from langchain_mcp_error
    adapters = [
        MCPAdapter(
            Client(
                StreamableHttpTransport(
                    endpoint.url,
                    headers=endpoint.session_headers(),
                    httpx_client_factory=endpoint.http_client_factory,
                )
            )
        )
        for endpoint in endpoints
    ]
    try:
        loaded = await asyncio.gather(*(adapter.list_tools() for adapter in adapters))
    except Exception as error:
        reraise_callback_error(error)
        raise
    return [tool for tools in loaded for tool in tools]


async def _endpoints(
    context: AionRuntimeContext | None,
    *,
    capability_references: Iterable[CapabilityReference],
    runtime_capability_references: Iterable[RuntimeCapabilityReference],
    jwt_manager: Any | None,
    base_url: str | None,
) -> list[AionMcpEndpoint]:
    references = tuple(capability_references)
    runtime_references = tuple(runtime_capability_references)
    if context is not None or any(ref.nearest for ref in references):
        return await aion_runtime_context_mcp_endpoints(
            context,
            capability_references=references,
            runtime_capability_references=runtime_references,
            jwt_manager=jwt_manager,
            base_url=base_url,
        )
    if runtime_references:
        raise ValueError("runtime context is required for runtime MCP references")
    endpoints = [
        await aion_mcp_endpoint(
            reference,
            jwt_manager=jwt_manager,
            base_url=base_url,
        )
        for reference in references
    ]
    return endpoints


def _endpoints_sync(
    context: AionRuntimeContext | None,
    *,
    capability_references: Iterable[CapabilityReference],
    runtime_capability_references: Iterable[RuntimeCapabilityReference],
    jwt_manager: Any | None,
    base_url: str | None,
) -> list[AionMcpEndpoint]:
    references = tuple(capability_references)
    runtime_references = tuple(runtime_capability_references)
    if context is not None or any(ref.nearest for ref in references):
        return aion_runtime_context_mcp_endpoints_sync(
            context,
            capability_references=references,
            runtime_capability_references=runtime_references,
            jwt_manager=jwt_manager,
            base_url=base_url,
        )
    if runtime_references:
        raise ValueError("runtime context is required for runtime MCP references")
    endpoints = [
        aion_mcp_endpoint_sync(
            reference,
            jwt_manager=jwt_manager,
            base_url=base_url,
        )
        for reference in references
    ]
    return endpoints


def _multi_server_config(
    endpoints: Iterable[AionMcpEndpoint],
) -> dict[str, dict[str, Any]]:
    config: dict[str, dict[str, Any]] = {}
    for endpoint in endpoints:
        config.update(endpoint.as_multi_server_config())
    return config


def _default_multi_server_client(config: dict[str, dict[str, Any]]) -> Any:
    try:
        from langchain_mcp_adapters.client import MultiServerMCPClient
    except ImportError as exc:
        if _not_installed(exc):
            raise missing_extra_error(_FEATURE, _EXTRA, exc) from exc
        raise MissingOptionalDependency(
            f"MultiServerMCPClient needs langchain-mcp-adapters, which failed "
            f"to import: {exc}\n"
            "langchain-mcp-adapters works with mcp below 2. With mcp 2, "
            "load_aion_mcp_tools loads the tools through langchain.mcp "
            "(langchain 1.4 or later).",
            name=exc.name,
        ) from exc

    class AionMultiServerMCPClient(MultiServerMCPClient):
        @asynccontextmanager
        async def session(self, server_name, *args, **kwargs):
            """Keep one stream open while resolving each call in its own turn."""
            async with AsyncExitStack() as stack:
                factory = self.connections.get(server_name, {}).get("httpx_client_factory")
                with session_setup(factory) as requests:
                    session = await stack.enter_async_context(super().session(server_name, *args, **kwargs))
                    compatible = requests.bind(session)
                if not compatible:
                    await stack.aclose()
                    connect = super().session

                    @asynccontextmanager
                    async def open_session(method):
                        options = {**kwargs, "auto_initialize": method != "initialize"}
                        with session_setup(factory):
                            async with connect(server_name, *args, **options) as fresh:
                                yield fresh

                    session = InvocationSession(open_session)
                try:
                    yield session
                finally:
                    requests.clear()

    return AionMultiServerMCPClient(config)


def _not_installed(adapters_error: ImportError) -> bool:
    return (
        isinstance(adapters_error, ModuleNotFoundError)
        and adapters_error.name == "langchain_mcp_adapters"
    )


def _no_mcp_library_error(
    adapters_error: ImportError,
    langchain_mcp_error: ImportError,
) -> MissingOptionalDependency:
    """Explain why neither MCP library loads, and what to install.

    Without ``langchain-mcp-adapters`` the LangGraph extra itself is missing.
    Otherwise the adapters are installed but cannot import, which happens next
    to mcp 2, and ``langchain.mcp`` is what that mcp needs.
    """
    if _not_installed(adapters_error):
        return missing_extra_error(_FEATURE, _EXTRA, adapters_error)
    return MissingOptionalDependency(
        f"{_FEATURE} found no MCP library that imports:\n"
        f"  langchain-mcp-adapters: {adapters_error}\n"
        f"  langchain.mcp: {langchain_mcp_error}\n\n"
        + format_hint(
            "langchain-mcp-adapters works with mcp below 2; langchain.mcp "
            "(langchain 1.4 or later) works with mcp 2. Install the one that "
            "matches your mcp",
            'pip install "langchain[mcp]>=1.4"  # mcp 2',
            'pip install "mcp<2"                # mcp 1, langchain-mcp-adapters',
        ),
        name=langchain_mcp_error.name,
    )


__all__ = [
    "AionLangGraphMcpResolver",
    "aion_langgraph_mcp_client",
    "aion_langgraph_mcp_server_config",
    "aion_langgraph_mcp_server_config_sync",
    "load_aion_mcp_tools",
]
