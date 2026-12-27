"""Control-plane contract and preflight for mixed MCP loads."""

from urllib.parse import quote

import httpx
import pytest

from aion.api import (
    AionAuthenticationError, AionCapabilityResolutionError, AionControlPlanePaths, CapabilityKey,
    CapabilityReference as Ref, CapabilitySubject, ResolutionScope, ResolutionStatus,
    resolve_capabilities, resolve_capabilities_sync,
)
from aion.core.runtime.context import AionRuntimeContext, ForwardedAttribution
from aion.core.runtime.context.registry import http_callback_scope
from aion.mcp import aion_runtime_context_mcp_endpoints, aion_runtime_context_mcp_endpoints_sync

ID = "55a51c28-e250-4c04-bc66-0cd537b7fe5e"
BASE = "https://api.example.test/foo"


class Manager:
    async def get_token(self):
        return "token"

    def get_token_sync(self):
        return "token"


OPTIONS = {"jwt_manager": Manager(), "base_url": BASE}


def resolved(key, target="Deployment"):
    prefix = "" if target == "ControlPlane" else f"/{target.lower()}s/{ID}"
    return {"key": key, "kind": "McpServer", "status": "resolved", "scope": "project" if prefix else "global",
            "subject": {"kind": target, "id": ID} if prefix else {"kind": target},
            "path": f"{prefix}/mcp/capabilities/{quote(key, safe='')}"}


@pytest.fixture
def posts(monkeypatch):
    calls = []

    def post(client, url, *, json, headers):
        assert url == BASE + "/capabilities/resolve?kind=McpServer"
        assert headers["Authorization"] == "Bearer token"
        calls.append((json["keys"], headers))
        body = {"results": [resolved(key) for key in json["keys"]],
                "reuse": {"maxAgeSeconds": 120 if len(calls) == 1 else 5}}
        return httpx.Response(post.status, json=post.body or body, request=httpx.Request("POST", url))

    async def apost(*args, **kwargs):
        return post(*args, **kwargs)

    post.status, post.body, post.calls = 200, None, calls
    monkeypatch.setattr(httpx.AsyncClient, "post", apost)
    monkeypatch.setattr(httpx.Client, "post", post)
    return post


@pytest.mark.asyncio
async def test_order_chunks_and_unchanged_callback(posts):
    assert not (await resolve_capabilities([], **OPTIONS)).results
    keys = ["K", "k"] + [str(i) for i in range(49)]
    with http_callback_scope("signed", rejected=False):
        result = await resolve_capabilities([" K ", *keys], **OPTIONS)
        assert all(headers["Aion-Usage-Attribution"] == "signed" for _, headers in posts.calls)
        conflict = AionRuntimeContext(callback_attribution=ForwardedAttribution("other"))
        with pytest.raises(AionAuthenticationError):
            await resolve_capabilities(["K"], context=conflict, **OPTIONS)
    assert [k for k, _ in posts.calls] == [keys[:50], keys[50:]]
    assert [r.key for r in result.results] == keys
    assert result.max_age_seconds == 5
    assert result.results[0].scope == ResolutionScope.PROJECT
    assert result.results[0].reference.subject.to_gql_input().deployment_id == ID


@pytest.mark.parametrize("kind", ["Distribution", "Environment", "ControlPlane", "Deployment"])
def test_direct_conversion_and_path_guard(kind, posts):
    key = "a b+%/c"
    posts.body = {"results": [resolved(key, kind)], "reuse": {"maxAgeSeconds": 90}}
    batch = resolve_capabilities_sync([key], **OPTIONS)
    result, = batch.results
    assert batch.max_age_seconds == 60 and result.status == ResolutionStatus.RESOLVED
    assert AionControlPlanePaths().capability_path(result.reference) == resolved(key, kind)["path"]
    with pytest.raises(ValueError):
        AionControlPlanePaths().capability_url(Ref.nearest_mcp(key=key))
    for bad in (None, " ", CapabilityKey.primary()):
        with pytest.raises(ValueError):
            Ref.nearest_mcp(key=bad)


@pytest.mark.asyncio
async def test_mixed_only_deduplicates_exact_urls_and_rejects_name_conflicts(posts):
    exact = Ref.mcp(CapabilitySubject.deployment(ID), key="a.b")
    nearest = Ref.nearest_mcp(key="a.b")
    endpoints = await aion_runtime_context_mcp_endpoints(
        None, capability_references=[exact, nearest, nearest, Ref.global_mcp()], **OPTIONS)
    assert [e.url for e in endpoints] == [BASE + resolved("a.b")["path"], BASE + "/mcp/capabilities/mcp.aion.metatools"]
    assert posts.calls[0][0] == ["a.b"]
    duplicates = aion_runtime_context_mcp_endpoints_sync(None, capability_references=[exact, exact], **OPTIONS)
    assert len(duplicates) == 2 and len(posts.calls) == 1
    with pytest.raises(AionCapabilityResolutionError, match="server name"):
        aion_runtime_context_mcp_endpoints_sync(
            None, capability_references=[nearest, Ref.nearest_mcp(key="a_b")], **OPTIONS)


def test_hidden_and_ambiguous_outcomes(posts):
    posts.body = {"results": [resolved("ok"), {"status": "ambiguous", "key": "tie"},
                              {"status": "unavailable", "key": "missing"}]}
    keys = ["ok", "tie", "missing"]
    assert resolve_capabilities_sync(keys, **OPTIONS).results[1].reference is None
    with pytest.raises(AionCapabilityResolutionError) as exc:
        aion_runtime_context_mcp_endpoints_sync(
            None, capability_references=[Ref.nearest_mcp(key=k) for k in keys], **OPTIONS)
    assert "tie (ambiguous)" in str(exc.value) and "missing (unavailable)" in str(exc.value)
    assert "explicit" in str(exc.value) and ID not in str(exc.value) and "ok" not in str(exc.value)


@pytest.mark.parametrize("body", [
    {"results": []}, {"results": [resolved("x"), resolved("x")]},
    *[{"results": [{**resolved("x"), **override}]} for override in [
        {"path": "https://foreign/x"}, {"path": "//foreign/x"}, {"path": "/other"},
        {"key": "other"}, {"scope": "global"}, {"kind": "A2AEndpoint"}, {"subject": {"kind": "unknown"}},
        {"subject": {"kind": "Deployment", "id": ID.upper()}}, {"status": "unavailable"}]],
    *[{"results": [resolved("x")], "reuse": {"maxAgeSeconds": age}} for age in (True, -1, 0.5, None)]
])
def test_invalid_responses(posts, body):
    posts.body = body
    with pytest.raises(AionCapabilityResolutionError, match="Invalid"):
        resolve_capabilities_sync(["x"], **OPTIONS)


@pytest.mark.parametrize("status", [401, 403, 404, 405, 500])
def test_no_fallback(posts, status):
    posts.status = status
    with pytest.raises(AionCapabilityResolutionError if status in (404, 405) else httpx.HTTPStatusError):
        resolve_capabilities_sync(["x"], **OPTIONS)
    assert len(posts.calls) == 1


def test_missing_daemon_from_bare_resolution_details(posts):
    from aion.api import AionDaemonIdentityRequired

    posts.status = 409
    posts.body = {"code": "daemon_identity_required", "resourceType": "Deployment",
                  "resourceId": ID, "retryable": False}
    with pytest.raises(AionDaemonIdentityRequired) as exc:
        resolve_capabilities_sync(["x"], **OPTIONS)
    assert exc.value.resource_id == ID


@pytest.mark.parametrize("size,count", [(0, 0), (1, 1), (50, 1), (51, 2)])
def test_request_count_per_distinct_key_set(size, count, posts):
    refs = [Ref.nearest_mcp(key=str(i)) for i in range(size)]
    aion_runtime_context_mcp_endpoints_sync(None, capability_references=[Ref.global_mcp(), *refs, *refs], **OPTIONS)
    assert len(posts.calls) == count
