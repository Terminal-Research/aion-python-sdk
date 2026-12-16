"""Google ADK toolset helpers for Aion MCP endpoints."""

from __future__ import annotations

from collections.abc import Iterable
from contextvars import ContextVar
from copy import copy
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, Callable

from aion.api.control_plane import (
    CapabilityReference,
    RuntimeCapabilityReference,
)
from aion.mcp import (
    AionMcpEndpoint,
    aion_mcp_endpoint,
    aion_mcp_endpoint_sync,
    aion_runtime_context_mcp_endpoints,
    aion_runtime_context_mcp_endpoints_sync,
)
from aion.mcp._session import session_setup
from aion.mcp.endpoints import _explicit_fallback
from aion.api.callback_errors import reraise_callback_error
from aion.core.runtime.context.registry import AionRuntimeContextRegistry

if TYPE_CHECKING:
    from aion.core.runtime.context.models import AionRuntimeContext

RuntimeContextProvider = Callable[[Any | None], "AionRuntimeContext | None"]
"""Callable that extracts an Aion runtime context from ADK context."""


def aion_adk_mcp_toolset(
    *,
    capability_references: Iterable[CapabilityReference] = (),
    runtime_capability_references: Iterable[RuntimeCapabilityReference] = (),
    jwt_manager: Any | None = None,
    base_url: str | None = None,
    context_provider: RuntimeContextProvider | None = None,
    tool_filter: Any | None = None,
    tool_name_prefix: str | None = None,
    require_confirmation: bool | Callable[..., bool] = False,
) -> Any:
    """Create a context-aware ADK ``BaseToolset`` for Aion MCP endpoints.

    A pooled session resolves credentials and the turn's attribution and
    trace for each request.

    Args:
        capability_references: Explicit MCP references to load. Use these when
            addressing primary capabilities or subjects derived from runtime
            data other than the active environment. Include
            ``CapabilityReference.global_mcp()`` when the global metatools MCP
            server should be connected.
        runtime_capability_references: MCP reference templates resolved from
            ADK's runtime context when ``get_tools`` is called.
        jwt_manager: Optional async JWT manager.
        base_url: Optional Aion API base URL.
        context_provider: Optional function that extracts ``AionRuntimeContext``
            from ADK's readonly context.
        tool_filter: Optional filter forwarded to ADK's ``McpToolset``.
        tool_name_prefix: Optional prefix forwarded to ADK's ``McpToolset``.
        require_confirmation: ADK confirmation policy forwarded to
            ``McpToolset``.

    Returns:
        A Google ADK ``BaseToolset`` that resolves Aion MCP tools at runtime.

    Raises:
        ImportError: If ``google-adk`` is not installed.
    """
    try:
        from google.adk.tools.base_toolset import BaseToolset
    except ImportError as exc:
        raise ImportError("aion_adk_mcp_toolset requires google-adk.") from exc

    provider = context_provider or default_adk_runtime_context
    references = tuple(capability_references)
    runtime_references = tuple(runtime_capability_references)

    class AionAdkMcpToolset(BaseToolset):
        """ADK toolset that resolves Aion MCP endpoints per invocation."""

        def __init__(self) -> None:
            # ADK collects a toolset's tools through
            # BaseToolset.get_tools_with_prefix, which reads the fields
            # BaseToolset.__init__ sets. The filter and the prefix go to each
            # endpoint's McpToolset instead, so they stay unset here.
            super().__init__()
            self._toolsets: dict[tuple[Any, ...], Any] = {}
            self._invocation = ContextVar("adk_mcp_invocation", default=None)

        async def get_tools(self, readonly_context: Any | None = None) -> list[Any]:
            """Return ADK tools available to the current Aion runtime context."""
            context = provider(readonly_context)
            endpoints = await _endpoints(
                context,
                capability_references=references,
                runtime_capability_references=runtime_references,
                jwt_manager=jwt_manager,
                base_url=base_url,
            )
            fallback = _explicit_fallback(context)
            tools: list[Any] = []
            for endpoint in endpoints:
                toolset = self._toolset_for(endpoint._for_pool(self._invocation))
                token = self._invocation.set(fallback)
                try:
                    result = toolset.get_tools(readonly_context)
                    if isawaitable(result):
                        result = await result
                except Exception as error:
                    reraise_callback_error(error)
                    raise
                finally:
                    self._invocation.reset(token)
                for tool in result:
                    if fallback is not None and callable(getattr(tool, "run_async", None)):
                        tool = _invocation_tool(tool, self._invocation, fallback)
                    tools.append(tool)
            return tools

        async def close(self) -> None:
            """Close cached ADK MCP toolsets when they expose a close method."""
            cached, self._toolsets = self._toolsets, {}
            for toolset in cached.values():
                close = getattr(toolset, "close", None)
                if close is None:
                    continue
                result = close()
                if isawaitable(result):
                    await result

        def _toolset_for(self, endpoint: AionMcpEndpoint) -> Any:
            key = _endpoint_cache_key(endpoint)
            toolset = self._toolsets.get(key)
            if toolset is None:
                toolset = _adk_mcp_toolset_from_endpoint(
                    endpoint,
                    tool_filter=tool_filter,
                    tool_name_prefix=tool_name_prefix,
                    require_confirmation=require_confirmation,
                )
                self._toolsets[key] = toolset
            return toolset

    return AionAdkMcpToolset()


def _invocation_tool(tool: Any, invocation: ContextVar, fallback: AionRuntimeContext) -> Any:
    """Bind a manual context to one returned tool without mutating ADK's shared tools."""
    bound = copy(tool)
    run = bound.run_async

    async def run_async(*args, **kwargs):
        current = default_adk_runtime_context(kwargs.get("tool_context"))
        token = invocation.set(current or fallback)
        try:
            return await run(*args, **kwargs)
        finally:
            invocation.reset(token)

    bound.run_async = run_async
    return bound


def aion_adk_mcp_toolsets_sync(
    context: AionRuntimeContext | None = None,
    *,
    capability_references: Iterable[CapabilityReference] = (),
    runtime_capability_references: Iterable[RuntimeCapabilityReference] = (),
    jwt_manager: Any | None = None,
    base_url: str | None = None,
    tool_filter: Any | None = None,
    tool_name_prefix: str | None = None,
    require_confirmation: bool | Callable[..., bool] = False,
) -> list[Any]:
    """Create direct ADK ``McpToolset`` instances for Aion endpoints.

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
        tool_filter: Optional filter forwarded to ADK's ``McpToolset``.
        tool_name_prefix: Optional prefix forwarded to ADK's ``McpToolset``.
        require_confirmation: ADK confirmation policy forwarded to
            ``McpToolset``.

    Returns:
        ADK ``McpToolset`` instances for the resolved endpoints.

    Raises:
        ImportError: If ``google-adk`` is not installed.
    """
    endpoints = _endpoints_sync(
        context,
        capability_references=capability_references,
        runtime_capability_references=runtime_capability_references,
        jwt_manager=jwt_manager,
        base_url=base_url,
    )
    return [
        _adk_mcp_toolset_from_endpoint(
            endpoint,
            tool_filter=tool_filter,
            tool_name_prefix=tool_name_prefix,
            require_confirmation=require_confirmation,
        )
        for endpoint in endpoints
    ]


def default_adk_runtime_context(readonly_context: Any | None) -> Any | None:
    """The Aion runtime context of the turn an ADK context object belongs to.

    ADK hands ``BaseToolset.get_tools`` a ``ReadonlyContext`` over the
    invocation. The server keeps the turn's runtime context on its invocation
    context (``AionInvocationContext.aion_runtime_context``), which
    ``ReadonlyContext`` does not expose, so it is read from the invocation
    behind the object. A context object that carries the runtime context
    itself, or in its state, is read from there first; and when the object
    carries none at all, the context of the turn running here is used, which
    the server installs for every turn.

    Args:
        readonly_context: ADK readonly context supplied to
            ``BaseToolset.get_tools``.

    Returns:
        An Aion runtime context when one is available, otherwise ``None``.
    """
    if readonly_context is not None:
        invocation = getattr(readonly_context, "_invocation_context", None)
        for holder in (readonly_context, invocation):
            for attribute in ("aion_runtime_context", "runtime_context"):
                context = getattr(holder, attribute, None)
                if context is not None:
                    return context
        context = _from_state(getattr(readonly_context, "state", None))
        if context is not None:
            return context
    return AionRuntimeContextRegistry.get_current_context()


def _from_state(state: Any | None) -> Any | None:
    """A runtime context kept in ADK state under one of its usual keys, or None."""
    getter = getattr(state, "get", None)
    if getter is None:
        return None
    return getter("aion_runtime_context") or getter("runtime_context")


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
    if context is not None:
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
    if context is not None:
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


def _adk_mcp_toolset_from_endpoint(
    endpoint: AionMcpEndpoint,
    *,
    tool_filter: Any | None,
    tool_name_prefix: str | None,
    require_confirmation: bool | Callable[..., bool],
) -> Any:
    try:
        from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
        from google.adk.tools.mcp_tool.mcp_session_manager import (
            StreamableHTTPConnectionParams,
        )
    except ImportError as exc:
        raise ImportError("Aion ADK MCP helpers require google-adk.") from exc

    factory = endpoint.http_client_factory
    toolset = McpToolset(
        connection_params=StreamableHTTPConnectionParams(
            url=endpoint.url,
            headers=endpoint.session_headers(),
            httpx_client_factory=factory,
        ),
        tool_filter=tool_filter,
        tool_name_prefix=tool_name_prefix,
        require_confirmation=require_confirmation,
    )
    # ADK owns the pool and acquires a session for both discovery and tool
    # calls. Bind the HTTP writer once when ADK opens a session, including
    # after reconnects. Keep the pool's key independent of the trace ID.
    manager = getattr(toolset, "_mcp_session_manager", None)
    if manager is not None:
        create = manager.create_session

        async def create_session(*args, **kwargs):
            with session_setup(factory) as requests:
                session = await create(*args, **kwargs)
                requests.bind(session)
                return session

        manager.create_session = create_session
    return toolset


def _endpoint_cache_key(endpoint: AionMcpEndpoint) -> tuple[Any, ...]:
    return (
        endpoint.name,
        endpoint.url,
        endpoint.transport,
        endpoint._session_cache_key(),
    )


__all__ = [
    "aion_adk_mcp_toolset",
    "aion_adk_mcp_toolsets_sync",
    "default_adk_runtime_context",
]
