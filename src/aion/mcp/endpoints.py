"""Remote Aion MCP endpoint helpers."""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from typing import Any, Protocol

from aion.api.control_plane import (
    AION_METATOOLS_MCP_CAPABILITY_KEY,
    AionControlPlanePaths,
    CapabilityKind,
    CapabilityReference,
    RuntimeCapabilityReference,
)
from aion.api.exceptions import AionAuthenticationError
from aion.api.callback_attribution import callback_headers, inject_trace_context
from aion.api.callback_errors import async_callback_response_hook
from aion.api.http import aion_jwt_manager
from aion.core.runtime.context import get_aion_runtime_context

if TYPE_CHECKING:
    from aion.core.runtime.context.models import AionRuntimeContext

class AsyncTokenManager(Protocol):
    """Async token provider used by remote Aion MCP endpoint builders."""

    async def get_token(self) -> str:
        """Return a current Aion bearer token or raise AionAuthenticationError."""


class SyncTokenManager(Protocol):
    """Synchronous token provider used by remote Aion MCP endpoint builders."""

    def get_token_sync(self) -> str:
        """Return a current Aion bearer token or raise AionAuthenticationError."""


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
        headers: HTTP headers to attach to MCP requests.
        transport: Transport name expected by the MCP adapter. LangChain MCP
            adapters use ``"http"`` for streamable HTTP MCP servers.
    """

    name: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    transport: str = "http"
    _trace_at_send: bool = field(default=False, kw_only=True, repr=False)

    def session_headers(self) -> dict[str, str]:
        """Return connection headers for the SDK's MCP HTTP client.

        The direct headers are a snapshot. A reusable adapter needs the trace
        of the call, including when discovery ran in a startup span. Preserve
        custom headers on manually constructed endpoints.
        """
        headers = dict(self.headers)
        if self._trace_at_send:
            headers.pop("traceparent", None)
            headers.pop("tracestate", None)
        return headers

    def as_langchain_config(self) -> dict[str, Any]:
        """Return a server config for ``MultiServerMCPClient``.

        Returns:
            A dictionary with the ``transport``, ``url``, and ``headers`` keys
            expected by LangChain's MCP adapter.
        """
        config: dict[str, Any] = {
            "transport": self.transport,
            "url": self.url,
            "httpx_client_factory": aion_mcp_http_client,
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


async def _trace_request(request) -> None:
    # HTTPX carries request extensions across redirects. Keep the trace on
    # the original gateway origin even when the transport follows redirects.
    origin = (request.url.scheme, request.url.host, request.url.port)
    if request.extensions.setdefault("aion.mcp.origin", origin) != origin:
        request.headers.pop("traceparent", None)
        request.headers.pop("tracestate", None)
        return
    inject_trace_context(request.headers, get_aion_runtime_context())


def aion_mcp_http_client(headers=None, timeout=None, auth=None, **_transport_options):
    """Use MCP transport defaults with request tracing and callback errors intact.

    The client comes from the installed mcp's ``create_mcp_http_client``: an
    ``httpx`` client with mcp 1, an ``httpx2`` client with mcp 2.

    Args:
        headers: Request-scoped endpoint credentials and attribution.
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

    client = create_mcp_http_client(headers=headers, timeout=timeout, auth=auth)
    client.event_hooks["request"].append(_trace_request)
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
    if not token:
        raise AionAuthenticationError("Unable to obtain an Aion API token.")

    return callback_headers(
        {"Authorization": f"Bearer {token}"},
        usage_attribution=usage_attribution, context=context, include_trace=True,
    )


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
        usage_attribution: Optional opaque usage-attribution carrier. When
            omitted, the current runtime request supplies it when available.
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
    return _reference_endpoint(
        normalized,
        token=token,
        usage_attribution=usage_attribution,
        base_url=base_url,
        name=name,
    )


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
        usage_attribution: Optional opaque usage-attribution carrier. When
            omitted, the current runtime request supplies it when available.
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
    return _reference_endpoint(
        normalized,
        token=token,
        usage_attribution=usage_attribution,
        base_url=base_url,
        name=name,
    )


async def aion_runtime_context_mcp_endpoints(
    context: AionRuntimeContext,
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
    return _runtime_context_endpoints(
        context,
        capability_references=capability_references,
        runtime_capability_references=runtime_capability_references,
        token=token,
        base_url=base_url,
    )


def aion_runtime_context_mcp_endpoints_sync(
    context: AionRuntimeContext,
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
    return _runtime_context_endpoints(
        context,
        capability_references=capability_references,
        runtime_capability_references=runtime_capability_references,
        token=token,
        base_url=base_url,
    )


def _runtime_context_endpoints(
    context: AionRuntimeContext,
    *,
    capability_references: Iterable[CapabilityReference],
    runtime_capability_references: Iterable[RuntimeCapabilityReference],
    token: str | None,
    base_url: str | None,
) -> list[AionMcpEndpoint]:
    headers = aion_mcp_authorization_headers(
        token,
        context=context,
    )
    paths = AionControlPlanePaths(base_url)
    endpoints: list[AionMcpEndpoint] = []

    references = [_mcp_reference(item) for item in capability_references]
    runtime_references: list[CapabilityReference] = []
    for template in runtime_capability_references:
        resolved = template.resolve(context)
        if resolved is not None:
            runtime_references.append(resolved)
    references.extend(_mcp_reference(item) for item in runtime_references)

    for reference in references:
        endpoints.append(
            AionMcpEndpoint(
                name=_capability_endpoint_name(reference),
                url=paths.capability_url(reference),
                headers=headers,
                _trace_at_send=True,
            )
        )
    return endpoints


def _reference_endpoint(
    reference: CapabilityReference,
    *,
    token: str | None,
    usage_attribution: str | None,
    base_url: str | None,
    name: str | None,
) -> AionMcpEndpoint:
    paths = AionControlPlanePaths(base_url)
    return AionMcpEndpoint(
        name=name or _capability_endpoint_name(reference),
        url=paths.capability_url(reference),
        _trace_at_send=True,
        headers=aion_mcp_authorization_headers(
            token,
            usage_attribution=usage_attribution,
        ),
    )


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
