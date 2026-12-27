"""Google ADK toolset helpers for Aion MCP endpoints."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import copy
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, Callable
from weakref import WeakKeyDictionary

from aion.api.callback_errors import reraise_callback_error
from aion.api.control_plane import (
    CapabilityReference,
    RuntimeCapabilityReference,
)
from aion.core.exceptions import AionCapabilityResolutionError, AionError
from aion.core.runtime.context.registry import AionRuntimeContextRegistry
from aion.mcp import (
    AionMcpEndpoint,
    aion_mcp_endpoint,
    aion_mcp_endpoint_sync,
    aion_runtime_context_mcp_endpoints,
    aion_runtime_context_mcp_endpoints_sync,
)
from aion.mcp._selection import _SelectionCache, _STALE
from aion.mcp._session import InvocationSession, session_setup
from aion.mcp.endpoints import _explicit_fallback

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

    For nearest keys each collection checks the active execution before
    applying the request's filters and prefix. Use one toolset per agent and
    await its close method at shutdown.

    A pooled session resolves credentials and the turn's attribution and
    trace for each request. Idle session workers retain no turn context.
    If MCP 1 session hooks are unavailable, the toolset opens a fresh
    session for each operation and logs a warning.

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
    nearest = any(ref.nearest for ref in references)

    class AionAdkMcpToolset(BaseToolset):
        """ADK toolset that resolves Aion MCP endpoints per invocation."""

        def __init__(self) -> None:
            # ADK collects a toolset's tools through
            # BaseToolset.get_tools_with_prefix, which reads the fields
            # BaseToolset.__init__ sets. The filter and the prefix go to each
            # endpoint's McpToolset instead, so they stay unset here.
            super().__init__()
            if nearest:
                self.tool_filter = tool_filter
                self._selections = _SelectionCache()
                self._confirmations = WeakKeyDictionary()
            self._toolsets: dict[tuple[Any, ...], Any] = {}
            self._invocation = ContextVar("adk_mcp_invocation", default=None)

        async def get_tools(self, readonly_context: Any | None = None) -> list[Any]:
            """Return ADK tools available to the current Aion runtime context."""
            context = provider(readonly_context)
            if nearest:
                binding = await self._selections.select(
                    context, references, runtime_references, jwt_manager, base_url, self._discover,
                    (tool_name_prefix, id(tool_filter), id(require_confirmation)),
                )
                pending = self._confirmations.setdefault(binding.entry, set())
                return [_selected_tool(tool, binding, provider, pending) for tool in binding.entry.tools
                        if self._is_tool_selected(tool, readonly_context)]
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

        async def _discover(self, endpoints, resources):
            tools = []
            for endpoint in endpoints:
                toolset = _adk_mcp_toolset_from_endpoint(
                    endpoint, tool_filter=None, tool_name_prefix=None, require_confirmation=require_confirmation,
                )
                resources.push_async_callback(toolset.close)
                try:
                    tools.extend(await toolset.get_tools(None))
                except Exception as error:
                    reraise_callback_error(error)
                    raise
            if len({tool.name for tool in tools}) != len(tools):
                raise AionCapabilityResolutionError("Duplicate tool names in the selected MCP servers.")
            return tools

        async def get_tools_with_prefix(self, readonly_context=None):
            """Collect for this execution even when ADK has repeated or missing invocation IDs."""
            if not nearest:
                return await super().get_tools_with_prefix(readonly_context)
            selected = await self.get_tools(readonly_context)
            if not tool_name_prefix:
                return selected

            # Let ADK adapt the declaration and name, keeping its prefix
            # cache on a throwaway view which cannot outlive this collection.
            class Prefixed(BaseToolset):
                async def get_tools(self, readonly_context=None):
                    return selected

            return await Prefixed(tool_name_prefix=tool_name_prefix).get_tools_with_prefix()

        async def close(self) -> None:
            """Close cached ADK MCP toolsets when they expose a close method."""
            if nearest:
                await self._selections.close()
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


def _selected_tool(tool, binding, provider, pending):
    """Bind one ADK tool without changing the pooled MCP implementation."""
    bound = copy(tool)
    # ADK decorates the session call with retry_on_errors, which also
    # retries tool denials. Skip only that decorator on this private copy.
    # Keep ADK's public confirmation, authentication and error handling.
    implementation = getattr(bound, "_run_async_impl", None)
    code = getattr(implementation, "__code__", None)
    if code and code.co_qualname == "retry_on_errors.<locals>.wrapper" and hasattr(implementation, "__wrapped__"):
        bound._run_async_impl = implementation.__wrapped__.__get__(bound)
    run = bound.run_async

    async def run_async(*, args, tool_context):
        call_id = getattr(tool_context, "function_call_id", None)
        confirmation = getattr(tool_context, "tool_confirmation", None)

        def approval_key():
            # ADK call IDs can repeat in other conversations on this executor.
            session = getattr(tool_context, "session", None)
            if not call_id or session is None:
                raise AionCapabilityResolutionError(_STALE)
            return session.app_name, session.user_id, session.id, call_id, tool.name

        async with binding.calling(provider(tool_context)):
            if confirmation is not None:
                approval = approval_key()
                if approval not in pending:
                    raise AionCapabilityResolutionError(_STALE)
                pending.remove(approval)
            result = await run(args=args, tool_context=tool_context)
            actions = getattr(tool_context, "actions", None)
            if confirmation is None and call_id in (getattr(actions, "requested_tool_confirmations", None) or {}):
                pending.add(approval_key())
            return result

    bound.run_async = run_async
    return bound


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

    def build():
        return McpToolset(
            connection_params=StreamableHTTPConnectionParams(
                url=endpoint.url,
                headers=endpoint.session_headers(),
                httpx_client_factory=factory,
            ),
            tool_filter=tool_filter,
            tool_name_prefix=tool_name_prefix,
            require_confirmation=require_confirmation,
        )

    toolset = build()
    manager = getattr(toolset, "_mcp_session_manager", None)
    create = getattr(manager, "create_session", None)
    if not callable(create):
        return _isolated_toolset(toolset, build)

    async def create_session(*args, **kwargs):
        with session_setup(factory) as requests:
            session = await requests.open(create, *args, **kwargs)
            if session is not None:
                return session

        @asynccontextmanager
        async def open_session(method):
            fresh = build()
            try:
                with session_setup(factory):
                    yield await fresh._mcp_session_manager.create_session(*args, **kwargs)
            finally:
                await fresh.close()

        return InvocationSession(open_session)

    try:
        manager.create_session = create_session
    except (AttributeError, TypeError):
        return _isolated_toolset(toolset, build)
    return toolset


def _isolated_toolset(toolset, build):
    """Use ADK's public discovery and execution methods if its pool cannot be bound."""
    logging.getLogger(__name__).warning("ADK session hooks unavailable. Using invocation-scoped MCP tools.")

    def scoped_tool(tool):
        if not callable(getattr(tool, "run_async", None)):
            return tool
        bound = copy(tool)

        async def run_async(*args, **kwargs):
            fresh = build()
            try:
                tools = await fresh.get_tools(kwargs.get("tool_context"))
                current = next((item for item in tools if item.name == tool.name), None)
                if current is None:
                    raise AionError("The MCP tool is unavailable in this invocation.")
                return await current.run_async(*args, **kwargs)
            finally:
                await fresh.close()

        bound.run_async = run_async
        return bound

    async def get_tools(readonly_context=None):
        fresh = build()
        try:
            return [scoped_tool(tool) for tool in await fresh.get_tools(readonly_context)]
        finally:
            await fresh.close()

    toolset.get_tools = get_tools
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
