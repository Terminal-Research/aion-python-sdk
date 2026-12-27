"""Exercise complete generations independently of either framework."""

import asyncio
import json
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from aion.api import AionCapabilityResolutionError, CapabilityReference
from aion.api.http.jwt_manager import AionJWTManager, Token
from aion.core.runtime.context import AionRuntimeContext, ForwardedAttribution
from aion.core.runtime.context._execution import _Execution, _Evidence, _invocation
from aion.mcp._failures import _observe
from aion.mcp._selection import _SelectionCache
from .test_resolution import BASE, ID, posts, Manager


class Version(AionJWTManager):
    def __init__(self):
        super().__init__()
        self.rotate("token")

    def rotate(self, value):
        self._token = Token(value, datetime.now(timezone.utc) + timedelta(hours=1), ID)

    async def _refresh_token(self):
        raise AssertionError("unnecessary refresh")


@contextmanager
def turn(carrier="A-1", ion="home"):
    async def verify(value, version):
        return _Evidence(_Execution("AionAgentIdentity", value.split("-")[0], ion), int(time.time()) + 3600)

    with _invocation(verify, ID):
        yield AionRuntimeContext(callback_attribution=ForwardedAttribution(carrier)) if carrier else None


class Harness:
    def __init__(self, capacity=8):
        self.manager = Version()
        self.cache = _SelectionCache(capacity)
        self.listed = []
        self.closed = []
        self.refs = (CapabilityReference.nearest_mcp(key="x"),)

    async def load(self, endpoints, resources):
        source = endpoints[0].headers.source
        assert not endpoints[0].session_headers()
        assert source.fallback is None
        self.listed.append(await source.headers())
        resources.callback(self.closed.append, len(self.listed))
        return [source]

    async def select(self, context):
        return await self.cache.select(context, self.refs, (), self.manager, BASE, self.load)


async def test_a_b_a_fresh_request_credentials_stale_snapshots_and_cleanup(posts):
    h = Harness()
    order = []
    for carrier in (None, "A-1", "A-2", "B-1", "A-3"):
        with turn(carrier) as ctx:
            current = await h.select(ctx)
            again = await h.select(ctx)
            assert current.entry is again.entry
            order.append(current)
            async with current.calling():
                headers = await current.entry.tools[0].headers()
            assert headers.get("Aion-Usage-Attribution") == carrier
            if carrier:
                with pytest.raises(AionCapabilityResolutionError):
                    async with order[0].calling():
                        pytest.fail("stale tool executed")
            if carrier == "A-1":
                h.manager.rotate("new")
                async with current.calling():
                    assert (await current.entry.tools[0].headers())["Authorization"] == "Bearer new"
                h.manager.rotate("token")
    assert order[1].entry is order[2].entry is order[4].entry
    assert len(h.listed) == len(posts.calls) == 3
    assert "A-1" not in repr(h.cache.entries)
    await h.cache.close()
    assert sorted(h.closed) == [1, 2, 3]


async def test_ttl_from_discovery_local_pinning_and_late_response(posts, monkeypatch):
    now = [0]
    monkeypatch.setattr("aion.mcp._selection.monotonic", lambda: now[0])
    h = Harness()
    with turn() as first:
        old = await h.select(first)
        now[0] = 59.9
        with turn("A-2") as other:
            assert (await h.select(other)).entry is old.entry
        now[0] = 60
        assert (await h.select(first)).entry is old.entry
        with turn("A-3") as other:
            new = await h.select(other)
            assert new.entry is not old.entry
        async with old.calling():
            old.entry.invalidate()
        with turn("A-4") as other:
            assert (await h.select(other)).entry is new.entry
            new.entry.invalidate()
            assert (await h.select(other)).entry is not new.entry
        with pytest.raises(AionCapabilityResolutionError):
            async with old.calling():
                pytest.fail()
    assert len(posts.calls) == 3
    await h.cache.close()


async def test_concurrent_waiters_and_failed_inventory(posts):
    h = Harness()
    begin, finish = asyncio.Event(), asyncio.Event()
    load = h.load

    async def slow(endpoints, resources):
        begin.set()
        await finish.wait()
        return await load(endpoints, resources)

    async def request(carrier):
        with turn(carrier) as ctx:
            binding = await h.select(ctx)
            async with binding.calling():
                assert (await binding.entry.tools[0].headers())["Aion-Usage-Attribution"] == carrier

    h.load = slow
    first = asyncio.create_task(request("A-1"))
    await begin.wait()
    second = asyncio.create_task(request("A-2"))
    cancelled = asyncio.create_task(request("A-3"))
    await asyncio.sleep(0)
    cancelled.cancel()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    await asyncio.gather(first, second)
    assert len(h.listed) == len(posts.calls) == 1

    async def failing(endpoints, resources):
        await load(endpoints, resources)
        raise TimeoutError

    h.load = failing
    with pytest.raises(TimeoutError):
        await request("B-1")
    assert h.closed == [2]
    h.load = load
    await request("B-2")
    assert len(h.listed) == len(posts.calls) == 3
    await h.cache.close()


async def test_capacity_and_uncertain_identity(posts):
    h = Harness(1)
    for value, ion in [("A", "one"), ("A", "other"), ("A", "one"), ("A", None), ("A", None)]:
        with turn(value, ion) as ctx:
            assert (await h.select(ctx)).entry is (await h.select(ctx)).entry
            assert len(h.cache.entries) == 1
    h.manager = Manager()
    for _ in range(2):
        with turn() as ctx:
            await h.select(ctx)
    assert len(posts.calls) == 7
    await h.cache.close()
    assert sorted(h.closed) == list(range(1, 8))


@pytest.mark.parametrize("status,body,session,evict", [
    (403, {}, False, True), (404, {}, False, True), (404, {}, True, False),
    (404, {"id": 1, "error": {"code": -32602}}, True, True),
    (404, {"id": 1, "error": {"code": -32602, "data": {"code": "mcp_target_not_found"}}}, True, True),
    (409, {"error": {"data": {"code": "daemon_identity_required"}}}, True, True),
    (200, {"error": {"code": -32003}}, True, True),
    (200, {"error": {"code": -32602}}, True, False),
    (200, {"result": {"isError": True, "error": {"code": -32003}}}, False, False),
    (200, {"method": "notifications/tools/list_changed"}, True, True),
    (403, {"error": {"data": {"kind": "spend_policy_denied"}}}, True, False),
    *[(code, {}, False, False) for code in (401, 402, 409, 429, 500, 503, 504)],
])
async def test_direct_signals_only(status, body, session, evict):
    request = httpx.Request("POST", BASE, headers={"Mcp-Session-Id": "1"} if session else {})
    response = httpx.Response(status, json=body, request=request)
    hits = []
    await _observe(BASE + "/other", lambda: pytest.fail())(response)
    await _observe(BASE, lambda: hits.append(1))(response)
    assert bool(hits) == evict


@pytest.mark.parametrize("error,evict", [
    ({"code": -32003}, True),
    ({"code": -32600, "data": {"code": "mcp_target_denied"}}, True),
    ({"code": -32602, "data": {"code": "mcp_target_not_found"}}, True),
    ({"code": -32602, "message": "Requested MCP target or capability was not found"}, False),
])
async def test_terminal_sse_error_without_consuming_or_replaying(error, evict):
    parts = [b"data: {}\r\n\r\nda", b"ta: " + json.dumps({"error": error}).encode(), b"\n\n"]

    async def stream():
        for part in parts:
            yield part

    hits = []
    response = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream(),
                              request=httpx.Request("POST", BASE))
    await _observe(BASE, lambda: hits.append(1))(response)
    assert not hits
    assert [part async for part in response.aiter_bytes()] == parts
    assert hits == ([1] if evict else [])


async def test_zero_age_keeps_only_local_entry_and_closes_after_calls(posts):
    from .test_resolution import resolved

    posts.body = {"results": [resolved("x")], "reuse": {"maxAgeSeconds": 0}}
    h = Harness()
    for i in range(2):
        with turn() as context:
            bound = await h.select(context)
            assert bound.entry is (await h.select(context)).entry
            assert not h.cache.entries
            async with bound.calling():
                bound.entry.invalidate()
                assert not bound.entry.closed
            assert len(posts.calls) == i + 1
        await asyncio.sleep(0)
        assert len(h.closed) == i + 1
    await h.cache.close()


async def test_snapshot_requires_same_invocation(posts):
    from aion.mcp import aion_mcp_endpoint
    h = Harness()
    with turn(None):
        endpoint = await aion_mcp_endpoint(h.refs[0], jwt_manager=h.manager, base_url=BASE)
        await endpoint.headers.source.headers()
    with turn(None), pytest.raises(AionCapabilityResolutionError):
        await endpoint.headers.source.headers()


async def test_runtime_distribution_changes_on_same_executor_and_workspace(posts):
    from types import SimpleNamespace
    from aion.api import CapabilitySubjectSource, RuntimeCapabilityReference

    h = Harness()
    runtime = RuntimeCapabilityReference.primary_mcp(CapabilitySubjectSource.INCOMING_DISTRIBUTION)
    for distribution in ("one", "two", "one"):
        with turn() as ctx:
            ctx = ctx.replace(distribution_extension_payload=SimpleNamespace(distribution=SimpleNamespace(id=distribution)))
            binding = await h.cache.select(ctx, h.refs, (runtime,), h.manager, BASE, h.load)
            assert binding.entry.key.references[-1].subject.value == distribution
            # The other distribution can already be warm. Dispatch still
            # needs the references the model saw during this turn.
            other = "two" if distribution == "one" else "one"
            changed = ctx.replace(
                distribution_extension_payload=SimpleNamespace(distribution=SimpleNamespace(id=other))
            )
            with pytest.raises(AionCapabilityResolutionError, match="new model decision"):
                await h.cache.select(changed, h.refs, (runtime,), h.manager, BASE, h.load, new_decision=False)
    assert len(posts.calls) == 2
    h.manager._token.organization_id = ID
    with turn() as ctx:
        ctx = ctx.replace(distribution_extension_payload=SimpleNamespace(distribution=SimpleNamespace(id="one")))
        await h.cache.select(ctx, h.refs, (runtime,), h.manager, BASE, h.load)
    assert len(posts.calls) == 3
    await h.cache.close()
