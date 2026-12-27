"""Scala-signed usage and the lifetime of a private selection check."""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import jwt
import pytest

from aion.core.exceptions import AionAuthenticationError
from aion.core.runtime.context._execution import _current, _invocation, _Owner
from aion.server.auth.usage import usage_scope
from aion.server.auth.verifier import InvalidTokenError, TokenVerifier, USAGE_TYPE
from tests.unit.support.tokens import AION_KEY, ControlPlane

DATA = json.loads(Path(__file__).with_name("usage-attribution.json").read_text())
OWNER = _Owner(DATA["version"])
TOKEN = DATA["daemon"]["token"]
CLAIMS = jwt.decode(TOKEN, options={"verify_signature": False})
pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    class Clock(datetime):
        seconds = CLAIMS["iat"] + 1

        @classmethod
        def now(cls, tz=timezone.utc):
            return datetime.fromtimestamp(cls.seconds, tz)

    monkeypatch.setattr("jwt.api_jwt.datetime", Clock)
    monkeypatch.setattr("aion.core.runtime.context._execution.time.time", lambda: Clock.seconds)
    return Clock


@pytest.mark.parametrize("case,kind", [("daemon", "AionAgentIdentity"), ("environment", "AionAgentEnvironment"),
                                       ("http", "http")])
async def test_scala_tokens(case, kind, clock, monkeypatch):
    keys = ControlPlane(DATA["jwks"])
    verifier = TokenVerifier(keys.key_source(), issuer=DATA["issuer"])
    await verifier.load()
    token = DATA[case]["token"]
    with pytest.raises(InvalidTokenError):
        await verifier.verify(token)
    deployment = DATA["deployment"] if case == "http" else None
    calls = []
    get_key = verifier.keys.key_for

    async def count(kid):
        calls.append(kid)
        await asyncio.sleep(0)
        return await get_key(kid)

    monkeypatch.setattr(verifier.keys, "key_for", count)
    with usage_scope(verifier, None, deployment=deployment) as request:
        results = await asyncio.gather(*(request.execution(token, OWNER) for _ in range(8)))
        assert all(item.kind == kind and item.id == (deployment or DATA[case]["id"]) for item in results)
        assert len(calls) == keys.requests == 1
        for carrier, owner in [(None, OWNER), (token, None), (token + "x", OWNER)]:
            with pytest.raises(AionAuthenticationError):
                await request.execution(carrier, owner)
        clock.seconds = CLAIMS["exp"]
        with pytest.raises(AionAuthenticationError, match="expired"):
            await request.execution(token, OWNER)
    assert _current.get() is None
    with pytest.raises(AionAuthenticationError):
        await request.execution(token, OWNER)
    await verifier.aclose()


async def test_rejects_invalid_proofs_and_cross_mode_callbacks():
    verifier = TokenVerifier(ControlPlane().key_source(), issuer=DATA["issuer"])
    await verifier.load()
    for change in ({"iss": "other"}, {"aud": "other"}, {"version": True}, {"sub": "{}"}, {"presenter": "{}"},
                   {"nbf": CLAIMS["exp"]}, {"iat": "1"}, {"exp": 0}, {"http_deployment_id": None},
                   {"metered_usage_context": "{}"}, {"metered_usage_context": json.dumps({
                       "payerOrganizationId": DATA["version"], "attribution": {"executionPrincipal": {
                           "principalType": {"AionUser": {}}, "principalId": DATA["version"]}}})}):
        token = jwt.encode({**CLAIMS, **change}, AION_KEY.key, algorithm="ES256",
                           headers={"kid": AION_KEY.kid, "typ": USAGE_TYPE})
        with usage_scope(verifier, OWNER.version) as request, pytest.raises(AionAuthenticationError):
            await request.execution(token, OWNER)
    for token in (AION_KEY.sign(CLAIMS, typ="other"), AION_KEY.sign(CLAIMS, typ=USAGE_TYPE)[:-8] + "AAAAAAAA"):
        with usage_scope(verifier, OWNER.version) as request, pytest.raises(AionAuthenticationError):
            await request.execution(token, OWNER)
    verifier = TokenVerifier(ControlPlane(DATA["jwks"]).key_source(), issuer=DATA["issuer"])
    for token, deployment in ((TOKEN, DATA["deployment"]), (DATA["http"]["token"], None),
                              (DATA["http"]["token"], DATA["version"])):
        with usage_scope(verifier, OWNER.version, deployment=deployment) as request, pytest.raises(AionAuthenticationError):
            await request.execution(token, OWNER)


async def test_request_cancellation_and_unverified_fallback():
    with _invocation() as invocation:
        assert await invocation.execution(TOKEN, OWNER) is None
        ready = asyncio.Event()

        async def wait(token, version):
            ready.set()
            await asyncio.Future()

        async def run():
            with _invocation(wait) as active:
                seen.append(active)
                await active.execution(TOKEN, OWNER)

        seen = []
        task = asyncio.create_task(run())
        await ready.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert seen[0].closed
        assert _current.get() is invocation


async def test_sync_helpers_share_the_invocation_check_and_fail_closed():
    verifier = TokenVerifier(ControlPlane(DATA["jwks"]).key_source(), issuer=DATA["issuer"])
    await verifier.load()
    with usage_scope(verifier, OWNER.version) as request:
        checked = request.execution_sync(TOKEN, OWNER)
        assert checked.id == DATA["daemon"]["id"]
        assert await request.execution(TOKEN, OWNER) == checked
        assert await asyncio.to_thread(request.execution_sync, TOKEN, OWNER) == checked
    with usage_scope(verifier, OWNER.version) as request, pytest.raises(AionAuthenticationError):
        request.execution_sync(TOKEN + "bad", OWNER)


async def test_rotated_keys_share_a_refresh_and_failure_never_downgrades():
    from aion.server.auth.verifier import KeysUnavailableError
    from tests.unit.support.tokens import Clock

    keys = ControlPlane()
    verifier = TokenVerifier(keys.key_source(Clock()), issuer=DATA["issuer"])
    await verifier.load()
    keys.document = DATA["jwks"]

    async def resolve():
        with usage_scope(verifier, OWNER.version) as request:
            return await request.execution(TOKEN, OWNER)

    results = await asyncio.gather(*(resolve() for _ in range(5)))
    assert keys.requests == 2 and all(result.id == DATA["daemon"]["id"] for result in results)
    keys.failing = True
    with usage_scope(verifier, OWNER.version) as request, pytest.raises(KeysUnavailableError):
        await request.execution(AION_KEY.sign(CLAIMS, typ=USAGE_TYPE), OWNER)
    await verifier.aclose()


async def test_ordinary_usage_can_have_no_payer_but_http_needs_a_covered_root():
    verifier = TokenVerifier(ControlPlane().key_source(), issuer=DATA["issuer"])
    claims = dict(CLAIMS)
    context = json.loads(claims["metered_usage_context"])
    context["payerOrganizationId"] = None
    claims["metered_usage_context"] = json.dumps(context)
    with usage_scope(verifier, OWNER.version) as request:
        result = await request.execution(AION_KEY.sign(claims, typ=USAGE_TYPE), OWNER)
        assert result.id == DATA["daemon"]["id"]
    claims = jwt.decode(DATA["http"]["token"], options={"verify_signature": False})
    context = json.loads(claims["metered_usage_context"])
    context["admission"]["fileCoverage"] = {"subjects": [], "ownerOnly": True}
    claims["metered_usage_context"] = json.dumps(context)
    with usage_scope(verifier, OWNER.version, deployment=DATA["deployment"]) as request:
        with pytest.raises(AionAuthenticationError):
            await request.execution(AION_KEY.sign(claims, typ=USAGE_TYPE), OWNER)
    await verifier.aclose()
