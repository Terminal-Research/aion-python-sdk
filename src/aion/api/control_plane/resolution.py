"""Authenticated, ordered capability lookup. Only direct paths constructed locally are callable."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

import httpx

from aion.api.callback_attribution import callback_headers
from aion.api.callback_errors import callback_response_hook, raise_callback_error
from aion.api.http import AionJWTManager, aion_jwt_manager
from aion.core.constants import AION_USAGE_ATTRIBUTION_HEADER
from aion.core.exceptions import AionAuthenticationError, AionCapabilityResolutionError
from aion.core.principal import canonical_uuid
from aion.core.runtime.context import AionRuntimeContext
from aion.core.runtime.context._execution import _current

from .models import CapabilityKind, CapabilityReference, CapabilitySubject
from .paths import AionControlPlanePaths


class ResolutionStatus(StrEnum):
    """Outcome for a single requested key."""

    RESOLVED = "resolved"
    UNAVAILABLE = "unavailable"
    AMBIGUOUS = "ambiguous"


class ResolutionScope(StrEnum):
    """The winning search rank, from closest to furthest."""

    ION = "ion"
    PROJECT = "project"
    ORGANIZATION = "organization"
    GLOBAL = "global"


@dataclass(frozen=True)
class CapabilityResolution:
    """One requested key and, on success, its direct reference and winning scope."""

    key: str
    status: ResolutionStatus
    reference: CapabilityReference | None = None
    scope: ResolutionScope | None = None


@dataclass(frozen=True)
class CapabilityResolutionBatch:
    """First-seen outcomes and the shortest allowed reuse lifetime across chunks."""

    results: tuple[CapabilityResolution, ...]
    max_age_seconds: int


def _outcome(item: dict, key: str) -> CapabilityResolution:
    if item["key"] != key:
        raise ValueError
    status = ResolutionStatus(item["status"])
    if status != ResolutionStatus.RESOLVED:
        if set(item) != {"key", "status"}:
            raise ValueError
        return CapabilityResolution(key, status)
    if item["kind"] != CapabilityKind.MCP_SERVER:
        raise ValueError
    target = item["subject"]
    scope = ResolutionScope(item["scope"])
    if scope == ResolutionScope.GLOBAL:
        if target != {"kind": "ControlPlane"}:
            raise ValueError
        subject = None
    else:
        build = {"Environment": CapabilitySubject.environment, "Deployment": CapabilitySubject.deployment,
                 "Distribution": CapabilitySubject.distribution}[target["kind"]]
        if set(target) != {"kind", "id"} or not canonical_uuid(target["id"]):
            raise ValueError
        subject = build(target["id"])
    direct = CapabilityReference.mcp(subject, key=key)
    if item["path"] != AionControlPlanePaths().capability_path(direct):
        raise ValueError
    return CapabilityResolution(key, status, direct, scope)


def _parse(response: httpx.Response, keys: list[str]) -> CapabilityResolutionBatch:
    if response.status_code in (404, 405):
        raise AionCapabilityResolutionError("This API does not support nearest capability resolution.")
    callback_response_hook(response)
    if response.status_code == 409:
        # Discovery returns bare configuration details. The direct MCP
        # endpoint puts the same details in JSON-RPC error.data.
        try:
            details = response.json()
        except ValueError:
            details = None
        raise_callback_error({"error": details})
    response.raise_for_status()
    try:
        data = response.json()
        if response.status_code != 200 or not isinstance(data["results"], list):
            raise ValueError
        results = tuple(_outcome(item, key) for item, key in zip(data["results"], keys, strict=True))
        age = data["reuse"]["maxAgeSeconds"] if "reuse" in data else 0
        if type(age) is not int or age < 0 or (age and any(r.reference is None for r in results)):
            raise ValueError
        return CapabilityResolutionBatch(results, min(age, 60))
    except (TypeError, KeyError, ValueError, RecursionError):
        raise AionCapabilityResolutionError("Invalid capability resolution response.") from None


def _headers(token, context, usage=None):
    if not token:
        raise AionAuthenticationError("Unable to obtain an Aion API token.")
    ambient = callback_headers(usage_attribution=usage)
    return callback_headers({"Authorization": f"Bearer {token}"}, context=context, include_trace=True,
                            usage_attribution=ambient.get(AION_USAGE_ATTRIBUTION_HEADER))


def _owner(manager, token):
    return manager._owner_for(token) if isinstance(manager, AionJWTManager) else None


async def _check(manager, token, headers):
    invocation = _current.get()
    if invocation is not None:
        return await invocation.execution(headers.get(AION_USAGE_ATTRIBUTION_HEADER), _owner(manager, token))
    return None


def _check_sync(manager, token, headers):
    invocation = _current.get()
    if invocation is not None:
        return invocation.execution_sync(headers.get(AION_USAGE_ATTRIBUTION_HEADER), _owner(manager, token))
    return None


def _chunks(keys):
    if isinstance(keys, str):
        raise ValueError("Supply a collection of concrete keys.")
    ordered = list(dict.fromkeys(CapabilityReference.nearest_mcp(key=k).key.require_concrete() for k in keys))
    return [ordered[i:i+50] for i in range(0, len(ordered), 50)]


def _join(batches):
    return CapabilityResolutionBatch(tuple(outcome for batch in batches for outcome in batch.results),
                                     min((batch.max_age_seconds for batch in batches), default=0))


def _url(base_url):
    return AionControlPlanePaths(base_url).api_base_url() + "/capabilities/resolve?kind=McpServer"


async def _resolve(chunks, headers, base_url):
    async with httpx.AsyncClient() as client:
        return _join([_parse(await client.post(_url(base_url), json={"keys": keys}, headers=headers), keys)
                      for keys in chunks])


def _resolve_sync(chunks, headers, base_url):
    with httpx.Client() as client:
        return _join([_parse(client.post(_url(base_url), json={"keys": keys}, headers=headers), keys)
                      for keys in chunks])


async def resolve_capabilities(keys: Iterable[str], *, context: AionRuntimeContext | None = None,
                               jwt_manager=None, base_url: str | None = None) -> CapabilityResolutionBatch:
    """Look up nearest MCP bindings without opening an MCP client.

    Args:
        keys: Concrete keys, deduplicated in order and sent in groups of up to 50.
        context: Optional runtime context. Active callback attribution still applies.
        jwt_manager: Async credential provider, by default the SDK manager.
        base_url: API origin including any path prefix.

    Returns:
        Outcomes for distinct keys. Inspect each successful reference to pin an exact target.
    """
    chunks = _chunks(keys)
    if not chunks:
        return _join([])
    manager = jwt_manager or aion_jwt_manager
    token = await manager.get_token()
    headers = _headers(token, context)
    await _check(manager, token, headers)
    batch = await _resolve(chunks, headers, base_url)
    await _check(manager, token, headers)
    return batch


def resolve_capabilities_sync(keys: Iterable[str], *, context: AionRuntimeContext | None = None,
                              jwt_manager=None, base_url: str | None = None) -> CapabilityResolutionBatch:
    """Look up nearest MCP bindings synchronously with the same validation as resolve_capabilities.

    Args:
        keys: Ordered concrete keys.
        context: Optional runtime context for the current callback.
        jwt_manager: Synchronous credential provider, by default the SDK manager.
        base_url: API origin including any path prefix.

    Returns:
        Typed outcomes for all distinct keys.
    """
    chunks = _chunks(keys)
    if not chunks:
        return _join([])
    manager = jwt_manager or aion_jwt_manager
    token = manager.get_token_sync()
    headers = _headers(token, context)
    _check_sync(manager, token, headers)
    batch = _resolve_sync(chunks, headers, base_url)
    _check_sync(manager, token, headers)
    return batch
