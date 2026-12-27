"""Optional, request-bound evidence on application-owned HTTP routes."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from starlette.requests import Request

from aion.core.runtime.context.registry import http_callback_scope
from aion.core.constants import AION_USAGE_ATTRIBUTION_HEADER
from aion.core.principal import InvalidPrincipalError, Principal, canonical_uuid

from .caller import Assurance
from .mode import deployment_id
from .usage import usage_scope
from .verifier import (
    CONTRACT_VERSION, InvalidTokenError, KeysUnavailableError, TokenClaim, TokenVerifier, claimed_kind,
)

_SCOPE_KEY = "aion.http_invocation"
_BROWSER_CONTRACT_VERSION = 2
_PRINCIPALS = {
    Assurance.ACCOUNT: "AionUser",
    Assurance.AGENT_CLIENT: "AionAgentIdentity",
    Assurance.SESSION: "AnonymousSession",
    Assurance.UNATTRIBUTED: "ExternalAnonymous",
}


@dataclass(frozen=True)
class HttpCaller:
    """The principal and assurance established by Aion, including anonymous traffic."""

    principal: Principal
    assurance: Assurance


@dataclass(frozen=True)
class HttpInvocation:
    """Aion's evidence for one request to a custom HTTP route.

    A verified request can be anonymous. Use ``is_authenticated_user`` for
    account access and ``workspace_membership_verified`` for members of the
    deployment's workspace. Aion checks membership for previews and interactive proxy links.
    """

    status: Literal["verified", "absent", "invalid", "unavailable"]
    caller: HttpCaller | None = None
    workspace_membership_verified: bool = False
    deployment_id: str | None = None
    version_id: str | None = None

    @property
    def is_authenticated_user(self) -> bool:
        """Whether Aion verified a signed-in user account for this request."""
        return self.status == "verified" and self.caller is not None and self.caller.assurance is Assurance.ACCOUNT


def get_http_invocation(request: Request) -> HttpInvocation:
    """Read the evidence Aion verified for this application request.

    Args:
        request: The FastAPI or Starlette request being handled.

    Returns:
        A verified caller or a status explaining why no identity is available.
        A handler must decide whether that caller may access the resource.
    """
    return request.scope.get(_SCOPE_KEY, HttpInvocation("absent"))


async def _check(request: Request, verifier: TokenVerifier, agent_key: str | None,
                 version_id: str | None) -> tuple[HttpInvocation, str | None]:
    headers = request.headers.getlist("authorization")
    carriers = request.headers.getlist(AION_USAGE_ATTRIBUTION_HEADER)
    tokens = []
    for header in headers:
        scheme, _, token = header.strip().partition(" ")
        if scheme.lower() == "bearer" and claimed_kind(token.strip()) is not TokenClaim.FOREIGN:
            tokens.append(token.strip())
    if not tokens and not carriers:
        return HttpInvocation("absent"), None
    if len(headers) != 1 or len(tokens) != 1 or len(carriers) != 1 or not carriers[0].strip():
        return HttpInvocation("invalid"), None
    if not agent_key or not verifier.accepts_invocations:
        return HttpInvocation("unavailable"), None
    claims = await verifier._http_claims(tokens[0])
    principal = Principal.from_subject(claims["sub"])
    assurance = Assurance(claims["assurance"])
    # Only browser routes carry an explicit membership result.
    member = claims.get("workspace_member")
    route = claims.get("route")
    if route in ("preview", "app"):
        if (claims["contract_version"] != _BROWSER_CONTRACT_VERSION or not isinstance(member, bool)
                or (route == "preview" and request.method != "GET") or assurance is not Assurance.ACCOUNT):
            return HttpInvocation("invalid"), None
    elif (route != "programmatic" or claims["contract_version"] != CONTRACT_VERSION
          or "workspace_member" in claims):
        return HttpInvocation("invalid"), None
    deployment = canonical_uuid(claims.get("deployment_id"))
    version = canonical_uuid(claims.get("version_id"))
    binding = b"\n".join((request.method.encode(), request.scope["path"].encode(), request.scope["query_string"]))
    if (
        claims["token_use"] != "http_invocation"
        or claims["iat"] != claims["nbf"] or claims["exp"] - claims["iat"] != 300
        or not deployment or not version or deployment_id() not in (None, deployment)
        or version_id not in (None, version) or claims.get("agent_key") != agent_key
        or _PRINCIPALS.get(assurance) != principal.type
        or (principal.id != "external-anonymous" if assurance is Assurance.UNATTRIBUTED
            else canonical_uuid(principal.id) is None)
        or claims.get("request_sha256") != sha256(binding).hexdigest()
        or claims.get("usage_sha256") != sha256(carriers[0].encode()).hexdigest()
    ):
        return HttpInvocation("invalid"), None
    invocation = HttpInvocation("verified", HttpCaller(principal, assurance),
                                workspace_membership_verified=member is True,
                                deployment_id=deployment, version_id=version)
    return invocation, carriers[0]


@asynccontextmanager
async def application_invocation(request: Request, verifier: TokenVerifier, agent_key: str | None,
                                 version_id: str | None) -> AsyncIterator[None]:
    """Scope caller and callback evidence through ASGI response completion."""
    try:
        invocation, carrier = await _check(request, verifier, agent_key, version_id)
    except KeysUnavailableError:
        invocation, carrier = HttpInvocation("unavailable"), None
    except (InvalidTokenError, InvalidPrincipalError, ValueError, TypeError):
        invocation, carrier = HttpInvocation("invalid"), None
    request.scope[_SCOPE_KEY] = invocation
    try:
        with (
            http_callback_scope(carrier, rejected=invocation.status in ("invalid", "unavailable")),
            usage_scope(verifier, invocation.version_id or version_id, deployment=invocation.deployment_id),
        ):
            yield
    finally:
        request.scope.pop(_SCOPE_KEY, None)
