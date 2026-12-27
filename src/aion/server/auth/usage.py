"""Verify usage solely to partition local selections. This never authenticates a caller."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime

import jwt

from aion.core.exceptions import AionAuthenticationError
from aion.core.principal import canonical_uuid
from aion.core.runtime.context._execution import _Evidence, _Execution, _invocation
from .verifier import (
    ALGORITHM, USAGE_TYPE, InvalidTokenError, TokenVerifier, _DuplicateMemberError, _no_duplicates, _check_claim_types,
)

_AUDIENCE = "aion-usage-attribution"
_REQUIRED = ["iss", "aud", "sub", "presenter", "version", "iat", "nbf", "exp", "metered_usage_context"]


def _object(value: str) -> dict:
    obj = json.loads(value, object_pairs_hook=_no_duplicates)
    if not isinstance(obj, dict):
        raise ValueError
    return obj


def _principal(value):
    if not isinstance(value, dict) or not isinstance(value.get("principalId"), str) or not value["principalId"]:
        raise ValueError
    kind = value["principalType"]
    if not isinstance(kind, dict) or len(kind) != 1 or not next(iter(kind)) or next(iter(kind.values())) != {}:
        raise ValueError
    return next(iter(kind))


def _execution(claims: dict, version: str, deployment: str | None, ion: str | None) -> _Execution:
    expected = {"principalId": version, "principalType": {"AionVersion": {}}}
    if (not canonical_uuid(version) or type(claims["version"]) is not int or claims["version"] != 1
            or not claims["iat"] <= claims["nbf"] < claims["exp"]
            or any(_object(claims[field]) != expected for field in ("sub", "presenter"))):
        raise ValueError
    context = _object(claims["metered_usage_context"])
    payer = context.get("payerOrganizationId")
    attribution = context["attribution"]
    if (payer is not None and not canonical_uuid(payer)) or not isinstance(attribution, dict):
        raise ValueError
    _principal(attribution["originatorPrincipal"])
    agent = attribution.get("agentPrincipal")
    if agent is not None and _principal(agent) != "AionAgentIdentity":
        raise ValueError
    executor = attribution.get("executionPrincipal")
    if deployment is not None:
        root = context["admission"]
        if (not payer or not canonical_uuid(deployment) or claims["http_deployment_id"] != deployment
                or not isinstance(root, dict) or not canonical_uuid(root["rootId"])
                or root["organizationId"] != payer or not datetime.fromisoformat(root["admittedAt"]).tzinfo
                or executor is not None or attribution.get("agentPrincipal") is not None
                or root.get("agentPrincipal") is not None
                or root["originatorPrincipal"] != attribution["originatorPrincipal"]):
            raise ValueError
        coverage = root.get("fileCoverage")
        if coverage is not None and (not isinstance(coverage, dict) or coverage.get("ownerOnly") is not False):
            raise ValueError
        return _Execution("http", deployment)
    if "http_deployment_id" in claims or not isinstance(executor, dict):
        raise ValueError
    for kind in ("AionAgentIdentity", "AionAgentEnvironment"):
        if executor["principalType"] == {kind: {}} and canonical_uuid(executor["principalId"]):
            return _Execution(kind, executor["principalId"], ion)
    raise ValueError


def usage_scope(verifier: TokenVerifier | None, version: str | None, *,
                deployment: str | None = None, ion: str | None = None):
    """Bind a lazy check to trusted runtime and invocation coordinates for this turn."""
    @contextmanager
    def checked(token):
        try:
            header, claims = verifier._parts(token)
            if header.get("typ") != USAGE_TYPE:
                raise ValueError
            yield header, claims
        except (InvalidTokenError, jwt.PyJWTError, ValueError, TypeError, KeyError, _DuplicateMemberError,
                RecursionError, OverflowError):
            raise AionAuthenticationError("Invalid signed usage attribution for this invocation.") from None

    def decode(token, expected, key):
        signed = jwt.decode(token, key=key.key, algorithms=[ALGORITHM], issuer=verifier.issuer,
                            audience=_AUDIENCE, options={"require": _REQUIRED, "strict_aud": True})
        if signed["iss"] != verifier.issuer:
            raise ValueError
        return _Evidence(_execution(signed, expected, deployment, ion), signed["exp"])

    async def verify(token: str, expected: str) -> _Evidence:
        with checked(token) as (header, claims):
            key = await verifier._verification_key(header, claims, _AUDIENCE)
            return decode(token, expected, key)

    def cached(token: str, expected: str) -> _Evidence:
        with checked(token) as (header, claims):
            _check_claim_types(claims)
            key = verifier.keys._loaded_key(header["kid"])
            if not key:
                raise AionAuthenticationError("Use the async loader to refresh the verification keys.")
            return decode(token, expected, key)

    return _invocation(verify if verifier else None, version, cached)
