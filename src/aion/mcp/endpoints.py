"""Remote Aion MCP endpoint helpers."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import cache
from importlib.metadata import PackageNotFoundError, version
from typing import Any, Protocol

import httpx

from aion.api.control_plane import (
    AION_METATOOLS_MCP_CAPABILITY_KEY,
    AionControlPlanePaths,
    CapabilityKind,
    CapabilityReference,
    RuntimeCapabilityReference,
)
from aion.api.control_plane.resolution import _check, _check_sync, _chunks, _headers, _resolve, _resolve_sync
from aion.core.exceptions import AionCapabilityResolutionError
from aion.api.exceptions import AionAuthenticationError
from aion.api.callback_attribution import (
    apply_callback_headers, callback_headers, inject_trace_context, valid_trace_context,
)
from aion.api.callback_errors import async_callback_response_hook
from aion.api.http import aion_jwt_manager
from aion.core.constants import AION_USAGE_ATTRIBUTION_HEADER, TRACEABILITY_EXTENSION_URI_V1
from aion.core.runtime.context import AionRuntimeContext, AionRuntimeExtensions, get_aion_runtime_context
from aion.mcp._authority import _snapshot_guard
from aion.mcp._failures import _observe
from aion.mcp._session import SessionRequests, mcp_major


# The standalone event stream reconnects in its original task. An explicit
# MCP 2 resumption starts in a different task with the sender's context.
_background_stream = ContextVar("aion_mcp_background_stream", default=None)


class AsyncTokenManager(Protocol):
    """Async token provider used by remote Aion MCP endpoint builders."""

    async def get_token(self) -> str:
        """Return a current Aion bearer token or raise AionAuthenticationError."""


class SyncTokenManager(Protocol):
    """Synchronous token provider used by remote Aion MCP endpoint builders."""

    def get_token_sync(self) -> str:
        """Return a current Aion bearer token or raise AionAuthenticationError."""


@dataclass(frozen=True, repr=False)
class _CallbackSource:
    """The reusable part of an endpoint. Never close over the discovery turn."""

    manager: AsyncTokenManager | SyncTokenManager | str
    fallback: AionRuntimeContext | None = None
    invocation: ContextVar[AionRuntimeContext | None] | None = None

    invalidate: Any = None
    guard: Any = None

    async def token_headers(self) -> dict[str, str]:
        """Refresh transport credentials without reading the opener's invocation."""
        if isinstance(self.manager, str):
            token = self.manager
        elif callable(getattr(self.manager, "get_token", None)):
            token = await self.manager.get_token()
        else:
            token = await asyncio.to_thread(self.manager.get_token_sync)
        if not token:
            raise AionAuthenticationError("Unable to obtain an Aion API token.")
        return {"Authorization": f"Bearer {token}"}

    def current_context(self) -> AionRuntimeContext | None:
        return get_aion_runtime_context() or (self.invocation.get() if self.invocation else self.fallback)

    def trace(self) -> dict[str, str]:
        headers = {}
        inject_trace_context(headers, self.current_context())
        return headers

    async def headers(self) -> dict[str, str]:
        auth = await self.token_headers()
        context = self.current_context()
        if self.guard is not None:
            await self.guard(auth["Authorization"][7:], context)
        return callback_headers(auth, context=context, include_trace=True)


def _explicit_fallback(context: AionRuntimeContext | None) -> AionRuntimeContext | None:
    """Support an explicit context outside a server without retaining a conversation."""
    if context is None or get_aion_runtime_context() is not None:
        return None
    trace = context.get_traceability() if isinstance(context, AionRuntimeContext) else None
    return AionRuntimeContext(
        callback_attribution=context.get_callback_attribution(),
        extensions=AionRuntimeExtensions({TRACEABILITY_EXTENSION_URI_V1: trace} if trace else {}),
    )


def _authenticated_headers(
    token: str | None, usage: str | None, context: AionRuntimeContext | None,
) -> dict[str, str]:
    if not token:
        raise AionAuthenticationError("Unable to obtain an Aion API token.")
    return callback_headers(
        {"Authorization": f"Bearer {token}"},
        context=context, usage_attribution=usage, include_trace=True,
    )


class _GeneratedHeaders(dict[str, str]):
    """Distinguish SDK snapshots from explicit HTTP overrides."""

    source: _CallbackSource

    def __init__(self, values):
        super().__init__(values)
        self._trace = {k: v for k, v in self.items() if k in ("traceparent", "tracestate")}

    def defaults(self) -> dict[str, str]:
        defaults = {k: v for k, v in self.items() if k.lower() not in _INVOCATION_HEADERS}
        for key, value in self.items():
            name = key.lower()
            if name in ("traceparent", "tracestate") and value != self._trace.get(name):
                defaults[name] = value
        return defaults


_INVOCATION_HEADERS = ("traceparent", "tracestate", AION_USAGE_ATTRIBUTION_HEADER.lower())


def _snapshot(
    token: str | None,
    manager: AsyncTokenManager | SyncTokenManager | None = None,
    *,
    context: AionRuntimeContext | None = None,
    usage: str | None = None,
) -> _GeneratedHeaders:
    headers = _GeneratedHeaders(_authenticated_headers(token, usage, context))
    headers.source = _CallbackSource(manager or token, _explicit_fallback(context))
    return headers


# langchain-mcp-adapters calls the streamable HTTP transport "streamable_http"
# in every release and takes "http" and "streamable-http" for it from 0.2.0 on;
# an earlier release rejects both with "Unsupported transport".
_ADAPTER_HTTP_ALIASES = ("http", "streamable-http")
_ADAPTER_HTTP_ALIASES_SINCE = (0, 2)


@cache
def _langchain_adapters_release() -> tuple[int, int] | None:
    """Return the installed ``langchain-mcp-adapters`` release as ``(major, minor)``.

    ``None`` when the package is not installed or its version does not start
    with two numbers. The installed metadata is read, not the package: the
    package cannot be imported next to mcp 2.
    """
    try:
        release = re.match(r"(\d+)\.(\d+)", version("langchain-mcp-adapters"))
    except PackageNotFoundError:
        return None
    return (int(release[1]), int(release[2])) if release else None


def _langchain_transport(transport: str) -> str:
    """Spell a transport the way the installed ``langchain-mcp-adapters`` accepts it."""
    release = _langchain_adapters_release()
    if transport in _ADAPTER_HTTP_ALIASES and release and release < _ADAPTER_HTTP_ALIASES_SINCE:
        return "streamable_http"
    return transport


@dataclass(frozen=True)
class AionMcpEndpoint:
    """Connection information for an Aion remote MCP server.

    The endpoint object is intentionally framework-neutral. Use
    :meth:`as_langchain_config` with ``langchain-mcp-adapters`` and wrap it in
    a mapping keyed by :attr:`name` before passing it to
    ``MultiServerMCPClient``.

    Attributes:
        name: Stable server name for multi-server MCP client maps.
        url: Absolute MCP server URL.
        headers: Snapshot for direct use in the invocation that built the endpoint.
            Use the SDK client factory for calls in later turns.
        transport: Transport the server speaks. ``"http"``, the default, is
            streamable HTTP. :meth:`as_langchain_config` spells it for the
            installed ``langchain-mcp-adapters``.
    """

    name: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    transport: str = "http"

    def session_headers(self) -> dict[str, str]:
        """Return connection defaults without a discovery trace or usage carrier."""
        if isinstance(self.headers, _GeneratedHeaders):
            return self.headers.defaults()
        return dict(self.headers)

    def _for_pool(self, invocation: ContextVar, *, invalidate=None, guard=None) -> AionMcpEndpoint:
        """Keep a renewing credential provider and stable defaults on a pooled connection."""
        if not isinstance(self.headers, _GeneratedHeaders):
            return self
        source = self.headers.source
        defaults = self.headers.defaults()
        if not isinstance(source.manager, str):
            defaults.pop("Authorization", None)
        headers = _GeneratedHeaders(defaults)
        headers.source = replace(source, fallback=None, invocation=invocation,
                                 invalidate=invalidate, guard=guard or source.guard)
        return replace(self, headers=headers)

    def _session_cache_key(self) -> tuple:
        defaults = tuple(sorted(self.session_headers().items()))
        if isinstance(self.headers, _GeneratedHeaders):
            source = self.headers.source
            return defaults, id(source.manager) if not isinstance(source.manager, str) else None
        return (defaults,)

    @property
    def http_client_factory(self):
        """Return the MCP transport factory bound to this endpoint's token manager."""
        if isinstance(self.headers, _GeneratedHeaders):
            source, url = self.headers.source, self.url

            def create_client(headers=None, timeout=None, auth=None, **options):
                return aion_mcp_http_client(
                    headers, timeout, auth, _source=source, _url=url,
                    _session=SessionRequests.claim(create_client, source.headers), **options,
                )

            return create_client
        return aion_mcp_http_client

    def as_langchain_config(self) -> dict[str, Any]:
        """Return a server config for ``MultiServerMCPClient``.

        The ``transport`` entry is :attr:`transport`, except that streamable
        HTTP is named ``"streamable_http"`` when the installed
        ``langchain-mcp-adapters`` is older than 0.2.0, the first release that
        accepts ``"http"``.

        Returns:
            A dictionary with the ``transport``, ``url``, ``headers`` and
            ``httpx_client_factory`` keys expected by LangChain's MCP adapter.
        """
        config: dict[str, Any] = {
            "transport": _langchain_transport(self.transport),
            "url": self.url,
            "httpx_client_factory": self.http_client_factory,
        }
        if self.headers:
            config["headers"] = self.session_headers()
        return config

    def as_multi_server_config(self) -> dict[str, dict[str, Any]]:
        """Return this endpoint keyed by :attr:`name` for MCP clients.

        Returns:
            A ``MultiServerMCPClient``-ready mapping containing this endpoint.
        """
        return {self.name: self.as_langchain_config()}


def _message_builder(client, session: SessionRequests | None, source: _CallbackSource | None):
    """Resolve MCP metadata before HTTP serialization and keep secrets out of the payload."""
    build = client.build_request

    def build_request(method, url, **kwargs):
        payload = kwargs.get("json")
        if method.upper() != "POST" or not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            return build(method, url, **kwargs)
        rpc, identifier = payload.get("method"), payload.get("id")
        params = payload.get("params")
        params = params if isinstance(params, dict) else {}
        meta = params.get("_meta") or {}
        if not isinstance(meta, dict):
            meta = {}
        selected = valid_trace_context(meta)
        if rpc == "tools/call" or meta:
            # An isolated MCP 2 worker may start a fresh trace for the same
            # request. Use the parent from before isolation for both carriers.
            if session and source and mcp_major() == 2:
                selected = session.sender_trace(source.trace) or selected
            # ADK and MCP may inject the global propagator's baggage into _meta.
            # Preserve application metadata and select one parent for both carriers.
            if not selected:
                explicit = httpx.Headers(kwargs.get("headers"))
                selected = valid_trace_context(explicit if "traceparent" in explicit else client.headers)
            if not selected and session and rpc and isinstance(identifier, (str, int)):
                selected = valid_trace_context(session.pending.get(identifier, {}))
            clean = {k: v for k, v in meta.items() if k.lower() not in ("baggage", "traceparent", "tracestate")}
            if meta or selected:
                kwargs["json"] = {**payload, "params": {**params, "_meta": {**clean, **selected}}}

        request = build(method, url, **kwargs)
        request.extensions["aion.mcp.rpc"] = (rpc, identifier)
        if selected:
            request.headers.pop("tracestate", None)
            request.headers.update(selected)
        return request

    return build_request


def aion_mcp_http_client(
    headers=None, timeout=None, auth=None, *, _source=None, _url=None, _session=None, **_transport_options,
):
    """Use MCP transport defaults with request tracing and callback errors intact.

    The client comes from the installed mcp's ``create_mcp_http_client``: an
    ``httpx`` client with mcp 1, an ``httpx2`` client with mcp 2.

    Args:
        headers: Connection defaults or a snapshot from the SDK header helper.
        _source: Token manager and optional explicit callback context.
        _session: Invocation headers for this persistent transport.
        _url: Configured gateway URL to which these credentials belong.
        timeout: MCP's timeout configuration, including its stream read timeout.
        auth: Optional transport authentication handler.
        **_transport_options: Further options a transport passes, such as
            FastMCP's ``follow_redirects``. They are accepted and left to the
            installed mcp's defaults, which decide redirect handling for
            requests that carry the endpoint's credentials.

    Returns:
        A new async HTTP client; its MCP session owns closing it.
    """
    from mcp.shared._httpx_utils import create_mcp_http_client

    source = _source
    if isinstance(headers, _GeneratedHeaders):
        source = source or headers.source
        headers = headers.defaults()

    session = _session
    target = httpx.URL(_url) if _url else None
    stream_marker = object()

    def maintenance(request):
        if request.method == "DELETE":
            return True
        if request.method == "POST" and session and session.detached():
            # MCP 2 queues a courtesy cancellation before the caller exits.
            # It may reach HTTP after the turn is gone. Only that cleanup
            # notice can use Version auth here. A late tool call must still
            # pass the selection guard and must never borrow the next turn.
            return request.extensions.get("aion.mcp.rpc") == ("notifications/cancelled", None)
        if request.method != "GET":
            return False
        if "last-event-id" not in request.headers:
            _background_stream.set(stream_marker)
        return _background_stream.get() is stream_marker or mcp_major() != 2

    async def prepare(request):
        # HTTPX copies extensions when following redirects. Do not reissue
        # credentials or trace context to a different destination.
        origin = (request.url.scheme, request.url.host, request.url.port)
        expected = ((target.scheme, target.host, target.port) if target
                    else request.extensions.setdefault("aion.mcp.origin", origin))
        if expected != origin:
            apply_callback_headers(request.headers, same_origin=False)
            return

        # Same-origin redirects carry the already resolved headers. In a
        # persistent session the writer has no caller context to re-resolve.
        if request.extensions.get("aion.mcp.prepared"):
            return
        supplied = session.take(request) if session else None
        if source is None:
            resolved = None
        elif supplied:
            resolved = supplied
        elif (session and session.bound) or (target and maintenance(request)):
            # Standalone streams and teardown may outlive their opener on
            # both transports. Explicit MCP 1 resumptions matched above.
            resolved = await source.token_headers()
            for name in _INVOCATION_HEADERS:
                request.headers.pop(name, None)
        elif session:
            resolved = await session.headers()
        else:
            resolved = await source.headers()
        apply_callback_headers(
            request.headers, same_origin=True, resolved=resolved,
            default_usage=client.headers.get(AION_USAGE_ATTRIBUTION_HEADER),
        )
        request.extensions["aion.mcp.prepared"] = True

    client = create_mcp_http_client(headers=headers, timeout=timeout, auth=auth)
    client.build_request = _message_builder(client, session, source)
    client.event_hooks["request"].append(prepare)
    if source and source.invalidate:
        client.event_hooks["response"].append(_observe(_url, source.invalidate))
    client.event_hooks["response"].append(async_callback_response_hook)
    return client


def aion_mcp_authorization_headers(
    token: str | None,
    *,
    usage_attribution: str | None = None,
    context: AionRuntimeContext | None = None,
) -> dict[str, str]:
    """Build authenticated headers for remote Aion MCP requests.

    Include the active W3C trace and signed usage carrier when available. Without
    one, Aion resolves attribution from the authenticated credentials; deployment
    credentials use the deployment's current daemon identity and workspace.

    Args:
        token: Aion JWT used as the bearer token.
        usage_attribution: Optional opaque usage-attribution carrier to
            preserve across this request.
        context: Explicit runtime scope, otherwise the current invocation.

    Returns:
        HTTP headers for Aion MCP requests.

    Raises:
        AionAuthenticationError: If no token is available.
    """
    return _snapshot(token, usage=usage_attribution, context=context)


async def aion_mcp_endpoint(
    reference: CapabilityReference | None = None,
    *,
    jwt_manager: AsyncTokenManager | None = None,
    usage_attribution: str | None = None,
    base_url: str | None = None,
    name: str | None = None,
) -> AionMcpEndpoint:
    """Create an authenticated endpoint for an Aion MCP capability reference.

    Args:
        reference: MCP capability reference to address. ``None`` selects the
            global Aion metatools MCP server.
        jwt_manager: Optional async token manager. Defaults to the SDK's
            global refreshing JWT manager.
        usage_attribution: Opaque carrier for this endpoint's header snapshot.
            Reusable clients resolve attribution on each call.
        base_url: Optional API base URL. Defaults to ``AION_API_HOST``.
        name: Optional server name used in multi-server MCP client maps.

    Returns:
        Authenticated endpoint metadata for the referenced MCP server.

    Raises:
        ValueError: If ``reference`` does not address an MCP server.
    """
    normalized = _mcp_reference(reference)
    manager = jwt_manager or aion_jwt_manager
    token = await manager.get_token()
    endpoints, _ = await _batch((normalized,), token, manager, base_url, None, usage_attribution)
    return replace(endpoints[0], name=name) if name else endpoints[0]


def aion_mcp_endpoint_sync(
    reference: CapabilityReference | None = None,
    *,
    jwt_manager: SyncTokenManager | None = None,
    usage_attribution: str | None = None,
    base_url: str | None = None,
    name: str | None = None,
) -> AionMcpEndpoint:
    """Create an authenticated Aion MCP endpoint synchronously.

    Args:
        reference: MCP capability reference to address. ``None`` selects the
            global Aion metatools MCP server.
        jwt_manager: Optional synchronous token manager. Defaults to the SDK's
            global refreshing JWT manager.
        usage_attribution: Opaque carrier for this endpoint's header snapshot.
            Reusable clients resolve attribution on each call.
        base_url: Optional API base URL. Defaults to ``AION_API_HOST``.
        name: Optional server name used in multi-server MCP client maps.

    Returns:
        Authenticated endpoint metadata for the referenced MCP server.

    Raises:
        ValueError: If ``reference`` does not address an MCP server.
    """
    normalized = _mcp_reference(reference)
    manager = jwt_manager or aion_jwt_manager
    token = manager.get_token_sync()
    endpoints, _ = _batch_sync((normalized,), token, manager, base_url, None, usage_attribution)
    return replace(endpoints[0], name=name) if name else endpoints[0]


async def aion_runtime_context_mcp_endpoints(
    context: AionRuntimeContext | None,
    *,
    capability_references: Iterable[CapabilityReference] = (),
    runtime_capability_references: Iterable[RuntimeCapabilityReference] = (),
    jwt_manager: AsyncTokenManager | None = None,
    base_url: str | None = None,
) -> list[AionMcpEndpoint]:
    """Create MCP endpoints available from a runtime context.

    Args:
        context: Current Aion runtime context.
        capability_references: Explicit MCP capability references. Use this
            for primary subject selection, distribution-scoped MCP, or any
            subject that should not default to the active environment. Include
            ``CapabilityReference.global_mcp()`` here when the global
            metatools MCP server should be connected.
        runtime_capability_references: Reference templates to resolve from
            ``context`` after the runtime subject is known.
        jwt_manager: Optional async token manager. Defaults to the SDK's
            global refreshing JWT manager.
        base_url: Optional API base URL. Defaults to ``AION_API_HOST``.

    Returns:
        Authenticated endpoint metadata for requested MCP servers.
    """
    manager = jwt_manager or aion_jwt_manager
    token = await manager.get_token()
    references = _effective(context, capability_references, runtime_capability_references)
    endpoints, _ = await _batch(references, token, manager, base_url, context)
    return endpoints


def aion_runtime_context_mcp_endpoints_sync(
    context: AionRuntimeContext | None,
    *,
    capability_references: Iterable[CapabilityReference] = (),
    runtime_capability_references: Iterable[RuntimeCapabilityReference] = (),
    jwt_manager: SyncTokenManager | None = None,
    base_url: str | None = None,
) -> list[AionMcpEndpoint]:
    """Create MCP endpoints from a runtime context synchronously.

    Args:
        context: Current Aion runtime context.
        capability_references: Explicit MCP capability references. Use this
            for primary subject selection, distribution-scoped MCP, or any
            subject that should not default to the active environment. Include
            ``CapabilityReference.global_mcp()`` here when the global
            metatools MCP server should be connected.
        runtime_capability_references: Reference templates to resolve from
            ``context`` after the runtime subject is known.
        jwt_manager: Optional synchronous token manager. Defaults to the SDK's
            global refreshing JWT manager.
        base_url: Optional API base URL. Defaults to ``AION_API_HOST``.

    Returns:
        Authenticated endpoint metadata for requested MCP servers.
    """
    manager = jwt_manager or aion_jwt_manager
    token = manager.get_token_sync()
    references = _effective(context, capability_references, runtime_capability_references)
    endpoints, _ = _batch_sync(references, token, manager, base_url, context)
    return endpoints


def _effective(context, references, templates) -> tuple[CapabilityReference, ...]:
    """Expand before comparing selections, including distribution-specific inputs."""
    effective = [_mcp_reference(item) for item in references]
    for template in templates:
        if context is None:
            raise ValueError("runtime context is required for runtime MCP references")
        if (resolved := template.resolve(context)) is not None:
            effective.append(_mcp_reference(resolved))
    return tuple(effective)


def _prepare(references, token, manager, context, usage):
    chunks = _chunks(ref.key.require_concrete() for ref in references if ref.nearest)
    if not chunks:
        return chunks, _snapshot(token, manager, context=context, usage=usage)
    headers = _GeneratedHeaders(_headers(token, context, usage))
    headers.source = _CallbackSource(manager, _explicit_fallback(context))
    return chunks, headers


async def _batch(references, token, manager, base_url, context, usage=None):
    chunks, headers = _prepare(references, token, manager, context, usage)
    batch = None
    if chunks:
        await _check(manager, token, headers)
        batch = await _resolve(chunks, headers, base_url)
        execution = await _check(manager, token, headers)
        headers.source = replace(headers.source, guard=_snapshot_guard(manager, token, headers, execution))
    return _destinations(references, headers, base_url, batch)


def _batch_sync(references, token, manager, base_url, context, usage=None):
    chunks, headers = _prepare(references, token, manager, context, usage)
    batch = None
    if chunks:
        _check_sync(manager, token, headers)
        batch = _resolve_sync(chunks, headers, base_url)
        execution = _check_sync(manager, token, headers)
        headers.source = replace(headers.source, guard=_snapshot_guard(manager, token, headers, execution))
    return _destinations(references, headers, base_url, batch)


def _destinations(references, headers, base_url, batch):
    direct = {}
    if batch:
        failed = [f"{r.key} ({r.status})" for r in batch.results if r.reference is None]
        if failed:
            raise AionCapabilityResolutionError(
                "Cannot load " + ", ".join(failed) + ". Choose an explicit target for ambiguous keys."
            )
        direct = {r.key: r.reference for r in batch.results}
    paths = AionControlPlanePaths(base_url)
    endpoints = []
    names, urls = set(), set()
    for ref in references:
        if ref.nearest:
            ref = direct[ref.key.require_concrete()]
        url = paths.capability_url(ref)
        name = _capability_endpoint_name(ref)
        if batch:
            if url in urls:
                continue
            if name in names:
                raise AionCapabilityResolutionError("Distinct MCP destinations generate the same server name.")
            names.add(name)
            urls.add(url)
        endpoints.append(AionMcpEndpoint(name=name, url=url, headers=headers))
    return endpoints, batch.max_age_seconds if batch else 0


def _mcp_reference(
    reference: CapabilityReference | None,
) -> CapabilityReference:
    normalized = (
        CapabilityReference.global_mcp() if reference is None else reference
    )
    if normalized.kind != CapabilityKind.MCP_SERVER:
        raise ValueError("Aion MCP endpoints require an MCP capability reference")
    return normalized


def _capability_endpoint_name(reference: CapabilityReference) -> str:
    if reference.subject is None and _is_metatools_key(reference):
        return "aion_metatools"
    if (
        reference.kind == CapabilityKind.MCP_SERVER
        and reference.subject is not None
        and reference.key.is_concrete
    ):
        return (
            f"aion_{reference.subject.server_name_fragment}_"
            f"{reference.key.server_name_fragment}"
        )
    return f"aion_{reference.server_name_fragment}"


def _is_metatools_key(reference: CapabilityReference) -> bool:
    if reference.key.is_primary:
        return False
    return (
        reference.key.require_concrete()
        == AION_METATOOLS_MCP_CAPABILITY_KEY
    )


__all__ = [
    "AionMcpEndpoint",
    "aion_mcp_endpoint",
    "aion_mcp_endpoint_sync",
    "aion_mcp_authorization_headers",
    "aion_runtime_context_mcp_endpoints",
    "aion_runtime_context_mcp_endpoints_sync",
]
