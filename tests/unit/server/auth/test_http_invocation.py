"""Exercise the HTTP contract vectors from the Scala HttpInvocationFixtures generator."""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import StreamingResponse
from starlette.routing import Route

from aion.api.callback_attribution import callback_headers
from aion.core.runtime.context import get_aion_runtime_context
from aion.core.exceptions import AionAuthenticationError
from aion.server.auth import Assurance, InvalidTokenError, TokenVerifier, get_http_invocation
from aion.server.core.middlewares.auth import AionAuthMiddleware
from tests.unit.support.tokens import AION_KEY, ControlPlane, verifier

VECTORS = json.loads(Path(__file__).with_name("http-invocations.json").read_text())
PATH = "/reports/a%20b?n=1&n=2"
USAGE = "Aion-Usage-Attribution"


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.delenv("DEPLOYMENT_ID", raising=False)

    class Clock(datetime):
        seconds = VECTORS["issued_at"]

        @classmethod
        def now(cls, tz=timezone.utc):
            return datetime.fromtimestamp(cls.seconds, tz)

    monkeypatch.setattr("jwt.api_jwt.datetime", Clock)
    return Clock


async def _report(request):
    evidence = get_http_invocation(request)
    caller = evidence.caller

    async def stream():
        await asyncio.sleep(0)
        context = get_aion_runtime_context()
        if evidence.status == "verified":
            assert context.get_callback_attribution().carrier == VECTORS["usage"]
        else:
            assert context is None
        try:
            carrier = callback_headers().get(USAGE)
        except AionAuthenticationError:
            carrier = "blocked"
        yield json.dumps([evidence.status, caller.principal.type if caller else None,
                          evidence.is_authenticated_user, evidence.workspace_membership_verified, carrier])

    return StreamingResponse(stream())


def _client(checker, agent="support", version=VECTORS["version_id"]):
    routes = [Route("/reports/{name}", _report, methods=["POST", "GET"])]
    app = Starlette(routes=routes, middleware=[Middleware(
        AionAuthMiddleware, verifier=checker, application_routes=routes, agent_key=agent, version_id=version,
    )])
    return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://local")


def _checker(control=None, audience=VECTORS["client_id"]):
    plane = control or ControlPlane(VECTORS["jwks"])
    return TokenVerifier(plane.key_source(), issuer="test-issuer", invocation_audience=audience)


def _headers(name="preview"):
    return [("Authorization", f"Bearer {VECTORS[name]}"), (USAGE, VECTORS["usage"])]


async def test_scala_http_callers_remain_distinct_through_stream_completion(clock):
    checker = _checker()
    await checker.load()
    async with _client(checker) as client:
        responses = await asyncio.gather(*(
            client.get(PATH, headers=_headers(name))
            for name in ("preview", "nonmember", "account", "guest", "client", "anonymous")
        ), client.get(PATH, headers={"Authorization": "Bearer private-application-token"}))
    assert [r.json() for r in responses] == [
        ["verified", "AionUser", True, True, VECTORS["usage"]],
        ["verified", "AionUser", True, False, VECTORS["usage"]],
        ["verified", "AionUser", True, False, VECTORS["usage"]],
        ["verified", "AnonymousSession", False, False, VECTORS["usage"]],
        ["verified", "AionAgentIdentity", False, False, VECTORS["usage"]],
        ["verified", "ExternalAnonymous", False, False, VECTORS["usage"]],
        ["absent", None, False, False, None],
    ]
    assert USAGE not in callback_headers()
    with pytest.raises(InvalidTokenError):
        await checker.verify(VECTORS["preview"])


@pytest.mark.parametrize("change", [
    "path", "agent", "method", "query", "version", "deployment", "audience", "expired", "usage",
    "duplicate", "incomplete", "unavailable", "a2a",
])
async def test_unverified_requests_still_reach_public_handlers_without_callback_authority(change, clock, monkeypatch):
    plane = ControlPlane(VECTORS["jwks"])
    plane.failing = change == "unavailable"
    checker = _checker(plane, "other" if change == "audience" else VECTORS["client_id"])
    await checker.load()
    headers = _headers()
    path = PATH
    if change == "path":
        path = PATH.replace("a%20b", "other")
    if change == "query":
        path = PATH + "&extra=1"
    if change == "deployment":
        monkeypatch.setenv("DEPLOYMENT_ID", VECTORS["client_id"])
    if change == "expired":
        clock.seconds += 400
    if change == "duplicate":
        headers.append(headers[0])
    if change == "usage":
        headers[1] = (USAGE, "other")
    if change == "incomplete":
        headers.pop()
    if change == "a2a":
        headers[0] = ("Authorization", f"Bearer {AION_KEY.invocation_token()}")
    async with _client(checker, agent="other" if change == "agent" else "support",
                       version="other" if change == "version" else VECTORS["version_id"]) as client:
        response = await client.request("POST" if change == "method" else "GET", path, headers=headers)
    assert response.json() == ["unavailable" if plane.failing else "invalid", None, False, False, "blocked"]
    assert USAGE not in callback_headers()


@pytest.mark.parametrize(("name", "updates"), [
    ("app", None),
    ("app", {"workspace_member": "false"}),
    ("app", {"contract_version": 1}),
    ("client", {"route": "app", "contract_version": 2, "workspace_member": True}),
    ("preview", None),
    ("preview", {"workspace_member": None}),
    ("preview", {"workspace_member": "false"}),
    ("preview", {"workspace_member": 1}),
    ("preview", {"contract_version": 1}),
    ("account", {"workspace_member": True}),
    ("client", {"route": "preview", "contract_version": 2, "workspace_member": True}),
])
async def test_inconsistent_verified_claims_grant_neither_identity_nor_membership(clock, monkeypatch, name, updates):
    checker = _checker()
    await checker.load()
    claims = await checker._http_claims(VECTORS[name])
    if updates is None:
        del claims["workspace_member"]
    else:
        claims.update(updates)

    async def verified_claims(_):
        return claims

    monkeypatch.setattr(checker, "_http_claims", verified_claims)
    async with _client(checker) as client:
        response = await client.get(PATH, headers=_headers(name))
    assert response.json() == ["invalid", None, False, False, "blocked"]


async def test_app_assets_and_forms_bind_the_method_and_current_membership(clock):
    checker = _checker()
    await checker.load()
    async with _client(checker) as client:
        asset = await client.get(PATH, headers=_headers("app"))
        form = await client.post(PATH, headers=_headers("form"))
        wrong = await client.get(PATH, headers=_headers("form"))
        direct = await client.post(PATH)
    assert asset.json() == ["verified", "AionUser", True, False, VECTORS["usage"]]
    assert form.json() == ["verified", "AionUser", True, True, VECTORS["usage"]]
    assert wrong.json()[0:4] == ["invalid", None, False, False]
    assert direct.json()[0:4] == ["absent", None, False, False]


async def test_a2a_agent_client_is_distinct_from_a_version():
    checker = verifier()
    await checker.load()
    token = AION_KEY.invocation_token(principal_type="AionAgentIdentity", assurance="agent-client")
    assert (await checker.verify(token)).assurance is Assurance.AGENT_CLIENT
    with pytest.raises(InvalidTokenError):
        await checker.verify(AION_KEY.invocation_token(assurance="agent-client"))
