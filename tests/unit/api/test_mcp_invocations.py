"""Exercise the MCP 1 transport's background writer, mocking only the HTTP response."""

import asyncio
import json
from contextlib import AsyncExitStack, contextmanager
from contextvars import ContextVar
from types import SimpleNamespace

import httpx
import pytest
from opentelemetry import context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from aion.adk.authoring.mcp import aion_adk_mcp_toolsets_sync
from aion.api import CapabilityReference
from aion.core.a2a.extensions.traceability import TraceabilityExtensionV1
from aion.core.constants import AION_USAGE_ATTRIBUTION_HEADER, TRACEABILITY_EXTENSION_URI_V1
from aion.core.runtime.context import (
    AionRuntimeContext, AionRuntimeContextRegistry, AionRuntimeExtensions, ForwardedAttribution,
)
from aion.langgraph.authoring import aion_langgraph_mcp_client, load_aion_mcp_tools
from aion.mcp import aion_mcp_authorization_headers
from aion.mcp.endpoints import aion_mcp_http_client

_current = ContextVar("call", default=None)
PARENTS = {key: f"00-{i:032x}-{i:016x}-01" for i, key in enumerate(("startup", "a", "b", "daemon"), 1)}


def runtime(key):
    if key is None or key == "startup":
        return None
    return AionRuntimeContext(
        extensions=AionRuntimeExtensions({
            TRACEABILITY_EXTENSION_URI_V1: TraceabilityExtensionV1(traceparent=PARENTS[key]),
        }),
        callback_attribution=ForwardedAttribution(f"usage-{key}") if key != "daemon" else None,
    )


@contextmanager
def turn(key):
    token = _current.set(key)
    parent = TraceContextTextMapPropagator().extract({
        "traceparent": PARENTS[key], "tracestate": f"vendor={key}",
    })
    span = context.attach(parent)
    try:
        yield
    finally:
        context.detach(span)
        _current.reset(token)


class Tokens:
    def get_token_sync(self):
        return f"token-{_current.get()}"

    async def get_token(self):
        await asyncio.sleep(0)
        return self.get_token_sync()


OPTIONS = dict(
    capability_references=[CapabilityReference.global_mcp()],
    base_url="https://api.test",
    jwt_manager=Tokens(),
)


@pytest.fixture
def gateway(monkeypatch):
    calls = []
    monkeypatch.setattr(AionRuntimeContextRegistry, "get_current_context", lambda: runtime(_current.get()))

    async def handle(_, request):
        data = json.loads(request.content)
        calls.append((data, request.headers))
        method = data["method"]
        if method == "initialize":
            result = {"protocolVersion": data["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "docs", "version": "1"}}
        elif method == "notifications/initialized":
            return httpx.Response(202)
        elif method == "tools/list":
            result = {"tools": [{"name": "search", "description": "Search docs",
                                 "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}}}]}
        elif method == "tools/call":
            await asyncio.sleep(0)
            result = {"content": [{"type": "text", "text": "ok"}]}
        else:
            assert method == "ping"
            result = {}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": data["id"], "result": result})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return calls


def assert_calls(calls, keys, *, metadata=False):
    found = []
    for data, headers in calls:
        if data["method"] != "tools/call":
            continue
        params = data["params"]
        key = params["arguments"]["q"]
        found.append(key)
        assert headers.get_list("traceparent") == [PARENTS[key]]
        assert headers.get("tracestate") == f"vendor={key}"
        assert headers["Authorization"] == f"Bearer token-{key}"
        assert headers.get(AION_USAGE_ATTRIBUTION_HEADER) == (None if key == "daemon" else f"usage-{key}")
        assert "token-" not in json.dumps(data) and "usage-" not in json.dumps(data)
        if metadata:
            assert params["_meta"]["traceparent"] == PARENTS[key]
            assert params["_meta"]["tracestate"] == f"vendor={key}"
    assert sorted(found) == sorted(keys)


@pytest.mark.parametrize("initial", ["startup", "a"])
async def test_langgraph_tools_use_the_invoking_turn(gateway, initial):
    with turn(initial):
        tool, = await load_aion_mcp_tools(**OPTIONS)

    async def invoke(key):
        with turn(key):
            await tool.ainvoke({"q": key})

    await asyncio.gather(*(invoke(key) for key in ("a", "b", "daemon")))
    assert_calls(gateway, ["a", "b", "daemon"])


async def test_explicit_runtime_works_outside_server(gateway):
    tool, = await load_aion_mcp_tools(runtime("b"), **OPTIONS)
    await tool.ainvoke({"q": "b"})
    data, headers = next(pair for pair in gateway if pair[0]["method"] == "tools/call")
    assert headers.get("traceparent") == PARENTS["b"]
    assert headers.get(AION_USAGE_ATTRIBUTION_HEADER) == "usage-b"


async def test_reuse_one_real_mcp_session_across_concurrent_turns(gateway):
    with turn("startup"):
        client = aion_langgraph_mcp_client(**OPTIONS)
        async with client.session("aion_metatools") as session:
            await session.list_tools()

            async def invoke(key):
                with turn(key):
                    await session.call_tool("search", {"q": key}, meta={"custom": key})

            await asyncio.gather(*(invoke(key) for key in ("a", "b", "daemon")))
            with turn("b"):
                await session.list_tools()
    assert sum(data["method"] == "initialize" for data, _ in gateway) == 1
    assert_calls(gateway, ["a", "b", "daemon"], metadata=True)
    assert gateway[-1][1]["traceparent"] == PARENTS["b"]
    for data, _ in gateway:
        if data["method"] == "tools/call":
            assert data["params"]["_meta"]["custom"] == data["params"]["arguments"]["q"]


async def test_a_toolset_built_before_the_turn_reuses_its_adk_session(gateway):
    with turn("startup"):
        toolset, = aion_adk_mcp_toolsets_sync(**OPTIONS)
        tool, = await toolset.get_tools()
    try:
        for key in ("a", "b", "daemon"):
            with turn(key):
                await tool.run_async(args={"q": key}, tool_context=SimpleNamespace())
                await toolset.get_tools()
                assert gateway[-1][1]["traceparent"] == PARENTS[key]
    finally:
        await toolset.close()
    assert sum(data["method"] == "initialize" for data, _ in gateway) == 1
    assert_calls(gateway, ["a", "b", "daemon"], metadata=True)


async def test_generated_direct_headers_are_refreshed_by_the_sdk_client(gateway):
    with turn("a"):
        client = aion_mcp_http_client(headers=aion_mcp_authorization_headers("static"))
    async with client:
        with turn("daemon"):
            await client.post("https://api.test/mcp", json={"method": "ping", "id": 1})
    _, headers = gateway[0]
    assert headers["traceparent"] == PARENTS["daemon"]
    assert headers["authorization"] == "Bearer static"
    assert AION_USAGE_ATTRIBUTION_HEADER not in headers


async def test_token_refresh_failure_never_uses_the_startup_bearer(gateway, monkeypatch):
    from aion.core.exceptions import AionAuthenticationError

    tokens = Tokens()
    with turn("startup"):
        client = aion_langgraph_mcp_client(**{**OPTIONS, "jwt_manager": tokens})
        async with client.session("aion_metatools") as session:
            with monkeypatch.context() as refresh:
                async def unavailable():
                    return None

                refresh.setattr(tokens, "get_token", unavailable)
                with turn("a"), pytest.raises(AionAuthenticationError):
                    await session.call_tool("search", {"q": "a"})
            with turn("b"):
                await session.call_tool("search", {"q": "b"})
    assert_calls(gateway, ["b"], metadata=True)


async def test_unscoped_call_does_not_inherit_a_previous_turn(gateway):
    async with AsyncExitStack() as stack:
        with turn("a"):
            client = aion_langgraph_mcp_client(**OPTIONS)
            session = await stack.enter_async_context(client.session("aion_metatools"))
        await session.call_tool("search", {"q": "background"})
    data, headers = next(pair for pair in gateway if pair[0]["method"] == "tools/call")
    assert "traceparent" not in headers and "tracestate" not in headers
    assert "traceparent" not in data["params"].get("_meta", {})
    assert AION_USAGE_ATTRIBUTION_HEADER not in headers
    assert headers["authorization"] == "Bearer token-None"


async def test_explicit_trace_metadata_survives_a_persistent_call(gateway):
    client = aion_langgraph_mcp_client(**OPTIONS)
    async with client.session("aion_metatools") as session:
        with turn("b"):
            await session.call_tool("search", {"q": "b"}, meta={"traceparent": PARENTS["a"]})
    data, _ = next(pair for pair in gateway if pair[0]["method"] == "tools/call")
    assert data["params"]["_meta"] == {"traceparent": PARENTS["a"]}


async def test_managed_client_keeps_an_explicit_parent_and_drops_sensitive_headers_on_redirect(monkeypatch):
    from aion.mcp import aion_mcp_endpoint

    seen = []

    async def redirect(_, request):
        seen.append(request.headers)
        if len(seen) == 1:
            return httpx.Response(307, headers={"location": "https://other.test/mcp"})
        return httpx.Response(200)

    monkeypatch.setattr(AionRuntimeContextRegistry, "get_current_context", lambda: runtime(_current.get()))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", redirect)
    endpoint = await aion_mcp_endpoint(base_url="https://api.test", jwt_manager=Tokens())
    async with endpoint.http_client_factory(headers=endpoint.session_headers()) as client:
        with turn("b"):
            await client.post(endpoint.url, headers={"TraceParent": PARENTS["a"]}, follow_redirects=True)
    assert seen[0]["traceparent"] == PARENTS["a"]
    assert "tracestate" not in seen[0]
    assert seen[0][AION_USAGE_ATTRIBUTION_HEADER] == "usage-b"
    for name in ("traceparent", "tracestate", "authorization", AION_USAGE_ATTRIBUTION_HEADER):
        assert name not in seen[1]


async def test_adk_explicit_contexts_are_isolated_without_a_server(gateway):
    from aion.adk.authoring.mcp import aion_adk_mcp_toolset

    toolset = aion_adk_mcp_toolset(**OPTIONS, context_provider=runtime)
    try:
        for key in ("a", "b", "daemon"):
            tool, = await toolset.get_tools(key)
            await tool.run_async(args={"q": key}, tool_context=SimpleNamespace())
    finally:
        await toolset.close()

    for data, headers in gateway:
        if data["method"] == "tools/call":
            key = data["params"]["arguments"]["q"]
            assert headers["traceparent"] == PARENTS[key]
            assert headers.get(AION_USAGE_ATTRIBUTION_HEADER) == (None if key == "daemon" else f"usage-{key}")


async def test_nested_discovery_cannot_replace_the_outer_credential_provider(gateway, monkeypatch):
    class NestedTokens:
        async def get_token(self):
            return "nested"

    handle = httpx.AsyncHTTPTransport.handle_async_request

    async def send_log(transport, request):
        response = await handle(transport, request)
        if request.url.host == "api.test" and json.loads(request.content)["method"] == "tools/list":
            log = {"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info", "data": "log"}}
            events = "".join(f"event: message\ndata: {json.dumps(event)}\n\n" for event in (log, response.json()))
            return httpx.Response(200, text=events, headers={"content-type": "text/event-stream"})
        return response

    async def on_log(*args):
        await load_aion_mcp_tools(**{**OPTIONS, "jwt_manager": NestedTokens(), "base_url": "https://nested.test"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send_log)
    client = aion_langgraph_mcp_client(**OPTIONS)
    # A session argument reaches the MCP session in every adapter release;
    # ``MultiServerMCPClient.callbacks`` exists from langchain-mcp-adapters 0.1.12.
    client.connections["aion_metatools"]["session_kwargs"] = {"logging_callback": on_log}
    with turn("a"):
        async with client.session("aion_metatools") as session:
            await session.list_tools()
            with turn("b"):
                await session.call_tool("search", {"q": "b"})
    assert any(headers["authorization"] == "Bearer nested" for _, headers in gateway)
    assert_calls(gateway, ["b"], metadata=True)


async def test_notification_headers_follow_the_sender(gateway, monkeypatch):
    handle = httpx.AsyncHTTPTransport.handle_async_request
    notifications = []

    async def capture(transport, request):
        if json.loads(request.content)["method"] == "notifications/progress":
            notifications.append(request.headers)
            return httpx.Response(202)
        return await handle(transport, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", capture)
    client = aion_langgraph_mcp_client(**OPTIONS)
    async with AsyncExitStack() as stack:
        with turn("a"):
            session = await stack.enter_async_context(client.session("aion_metatools"))
        with turn("b"):
            await session.send_progress_notification("b", 0.5)
        await session.send_progress_notification("background", 0.5)
        await session.send_ping()
    first, second = notifications
    assert first[AION_USAGE_ATTRIBUTION_HEADER] == "usage-b"
    assert first["traceparent"] == PARENTS["b"]
    assert "traceparent" not in second and AION_USAGE_ATTRIBUTION_HEADER not in second


async def test_explicit_sse_resumption_uses_the_resuming_invocation(gateway, monkeypatch):
    from mcp import types
    from mcp.shared.message import ClientMessageMetadata

    handle = httpx.AsyncHTTPTransport.handle_async_request
    resumes = []

    async def resume(transport, request):
        if request.method == "GET":
            resumes.append(request.headers)
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text='event: message\ndata: {"jsonrpc":"2.0","id":123,"result":{}}\n\n')
        return await handle(transport, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", resume)
    client = aion_langgraph_mcp_client(**OPTIONS)
    with turn("a"):
        async with client.session("aion_metatools") as session:
            with turn("b"):
                await session.send_request(
                    types.ClientRequest(types.PingRequest()), types.EmptyResult,
                    metadata=ClientMessageMetadata(resumption_token="evt-1"),
                )
            assert not session._write_stream._requests.pending
            assert not session._write_stream._requests.resumptions
    headers, = resumes
    assert headers["last-event-id"] == "evt-1"
    assert headers["traceparent"] == PARENTS["b"]
    assert headers[AION_USAGE_ATTRIBUTION_HEADER] == "usage-b"
    assert headers["authorization"] == "Bearer token-b"


async def test_adk_session_maintenance_has_only_version_authentication(gateway, monkeypatch):
    handle = httpx.AsyncHTTPTransport.handle_async_request
    maintenance = {}

    async def stateful(transport, request):
        if request.method in ("GET", "DELETE"):
            maintenance[request.method] = request.headers
            return httpx.Response(405 if request.method == "GET" else 200)
        response = await handle(transport, request)
        if json.loads(request.content)["method"] == "initialize":
            response.headers["mcp-session-id"] = "session"
        return response

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", stateful)
    toolset, = aion_adk_mcp_toolsets_sync(**OPTIONS)
    try:
        with turn("a"):
            await toolset.get_tools()
    finally:
        await toolset.close()
    assert maintenance.keys() == {"GET", "DELETE"}
    for headers in maintenance.values():
        assert headers["authorization"].startswith("Bearer ")
        for header in (AION_USAGE_ATTRIBUTION_HEADER, "traceparent", "tracestate"):
            assert header not in headers


async def test_server_ping_response_never_borrows_the_opener(gateway, monkeypatch):
    handle = httpx.AsyncHTTPTransport.handle_async_request
    replies = []

    async def ping(transport, request):
        data = json.loads(request.content)
        if "method" not in data:
            replies.append(request.headers)
            return httpx.Response(202)
        response = await handle(transport, request)
        if data["method"] == "tools/list":
            events = [{"jsonrpc": "2.0", "method": "ping", "id": 42}, response.json()]
            body = "".join(f"event: message\ndata: {json.dumps(event)}\n\n" for event in events)
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
        return response

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", ping)
    with turn("a"):
        async with aion_langgraph_mcp_client(**OPTIONS).session("aion_metatools") as session:
            with turn("b"):
                await session.list_tools()
                await session.send_ping()
    headers, = replies
    assert AION_USAGE_ATTRIBUTION_HEADER not in headers
    assert "traceparent" not in headers


async def test_adk_rotates_the_version_jwt_without_reopening_the_session(gateway):
    from aion.adk.authoring.mcp import aion_adk_mcp_toolset

    toolset = aion_adk_mcp_toolset(**OPTIONS)
    try:
        for key in ("a", "b", "daemon"):
            with turn(key):
                tool, = await toolset.get_tools()
                await tool.run_async(args={"q": key}, tool_context=SimpleNamespace())
        assert sum(data["method"] == "initialize" for data, _ in gateway) == 1
        assert_calls(gateway, ["a", "b", "daemon"])
        assert len(toolset._toolsets) == 1
    finally:
        await toolset.close()
    assert not toolset._toolsets


async def test_adk_concurrent_manual_contexts_share_one_pool(gateway):
    from aion.adk.authoring.mcp import aion_adk_mcp_toolset

    toolset = aion_adk_mcp_toolset(**OPTIONS, context_provider=runtime)
    try:
        tools = [await toolset.get_tools(key) for key in ("a", "b", "daemon")]
        await asyncio.gather(*(tool.run_async(args={"q": key}, tool_context=SimpleNamespace())
                               for (tool,), key in zip(tools, ("a", "b", "daemon"))))
        assert sum(data["method"] == "initialize" for data, _ in gateway) == 1
        assert len(toolset._toolsets) == 1
        for data, headers in gateway:
            if data["method"] == "tools/call":
                key = data["params"]["arguments"]["q"]
                assert headers["traceparent"] == PARENTS[key]
                assert headers.get(AION_USAGE_ATTRIBUTION_HEADER) == (None if key == "daemon" else f"usage-{key}")
    finally:
        await toolset.close()


async def test_manual_initialization_preserves_stream_lifetime(gateway):
    client = aion_langgraph_mcp_client(**OPTIONS)
    async with AsyncExitStack() as stack:
        with turn("a"):
            session = await stack.enter_async_context(client.session("aion_metatools", auto_initialize=False))
        assert not gateway
        with turn("b"):
            await session.initialize()
            await session.call_tool("search", {"q": "b"})
    assert gateway[0][1][AION_USAGE_ATTRIBUTION_HEADER] == "usage-b"
    assert_calls(gateway, ["b"], metadata=True)
    assert session._write_stream.statistics().open_send_streams == 0


async def test_cancelled_queued_send_drops_credentials(gateway, monkeypatch):
    client = aion_langgraph_mcp_client(**OPTIONS)
    async with client.session("aion_metatools") as session:
        waiting = asyncio.Event()

        async def block(message):
            waiting.set()
            await asyncio.Event().wait()

        with monkeypatch.context() as paused:
            paused.setattr(session._write_stream._stream, "send", block)
            with turn("a"):
                task = asyncio.create_task(session.send_ping())
                await asyncio.wait_for(waiting.wait(), 2)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert not session._write_stream._requests.pending
        with turn("b"):
            await session.call_tool("search", {"q": "b"})
    assert_calls(gateway, ["b"])


@pytest.mark.parametrize("mode", ["metadata", "http", "both", "malformed"])
async def test_tool_trace_override_reaches_both_gateway_carriers(gateway, mode):
    client = aion_langgraph_mcp_client(**OPTIONS)
    if mode in ("http", "both"):
        client.connections["aion_metatools"]["headers"]["TraceParent"] = PARENTS["a"]
    meta = {"custom": "keep", "tracestate": "orphan=value"}
    if mode in ("metadata", "both"):
        meta.update(traceparent=PARENTS["daemon"], tracestate="explicit=yes")
    if mode == "malformed":
        meta["traceparent"] = "invalid"
    async with client.session("aion_metatools") as session:
        with turn("b"):
            await session.call_tool("search", {"q": "b"}, meta=meta)
    data, headers = next(pair for pair in gateway if pair[0]["method"] == "tools/call")
    sent = data["params"]["_meta"]
    expected = {"http": "a", "malformed": "b"}.get(mode, "daemon")
    state = {"http": None, "malformed": "vendor=b"}.get(mode, "explicit=yes")
    assert headers.get_list("traceparent") == [PARENTS[expected]]
    assert headers.get("tracestate") == state
    assert sent["traceparent"] == PARENTS[expected]
    assert sent.get("tracestate") == state
    assert sent["custom"] == "keep"
    assert headers[AION_USAGE_ATTRIBUTION_HEADER] == "usage-b"


async def test_adk_omits_ambient_baggage_from_rpc_metadata(gateway):
    from opentelemetry import baggage

    toolset, = aion_adk_mcp_toolsets_sync(**OPTIONS)
    try:
        with turn("a"):
            token = context.attach(baggage.set_baggage("private", "sensitive"))
            try:
                tool, = await toolset.get_tools()
                await tool.run_async(args={"q": "a"}, tool_context=SimpleNamespace())
            finally:
                context.detach(token)
    finally:
        await toolset.close()
    assert_calls(gateway, ["a"], metadata=True)
    for data, headers in gateway:
        assert "baggage" not in data.get("params", {}).get("_meta", {})
        assert "baggage" not in headers


@pytest.mark.parametrize("managed", [False, True])
async def test_mcp_validates_attribution_on_the_actual_request(gateway, managed):
    from aion.core.exceptions import AionAuthenticationError

    headers = aion_mcp_authorization_headers("token") if managed else {"Authorization": "Bearer static"}
    message = {"method": "ping", "id": 1}
    url = "https://api.test/mcp"
    async with aion_mcp_http_client(headers=headers) as client:
        with turn("daemon"):
            await client.post(url, json=message, headers={
                "Aion-Caller-Id": "retired", AION_USAGE_ATTRIBUTION_HEADER: "explicit",
            })
            assert "Aion-Caller-Id" not in gateway[-1][1]
            assert gateway[-1][1][AION_USAGE_ATTRIBUTION_HEADER] == "explicit"
            await client.post(url, json=message)
            assert AION_USAGE_ATTRIBUTION_HEADER not in gateway[-1][1]
        with turn("a"):
            for pairs in (
                [("Aion-Principal-Selector", "invalid")],
                [(AION_USAGE_ATTRIBUTION_HEADER, "usage-b")],
                [(AION_USAGE_ATTRIBUTION_HEADER, "")],
                [(AION_USAGE_ATTRIBUTION_HEADER, "usage-a")] * 2,
            ):
                with pytest.raises(AionAuthenticationError):
                    await client.post(url, json=message, headers=pairs)
            await client.post(url, json=message)
            assert gateway[-1][1].get_list(AION_USAGE_ATTRIBUTION_HEADER) == ["usage-a"]
    assert len(gateway) == 3


async def test_explicit_snapshot_attribution_does_not_become_a_client_default(gateway):
    from aion.mcp import aion_mcp_endpoint

    with turn("a"):
        endpoint = await aion_mcp_endpoint(
            usage_attribution="usage-a", jwt_manager=Tokens(), base_url="https://api.test",
        )
        assert endpoint.headers[AION_USAGE_ATTRIBUTION_HEADER] == "usage-a"
        client = endpoint.http_client_factory(headers=endpoint.session_headers())
    async with client:
        with turn("daemon"):
            await client.post(endpoint.url, json={"method": "ping", "id": 1})
        await client.post(endpoint.url, json={"method": "ping", "id": 2})
        with turn("b"):
            await client.post(endpoint.url, json={"method": "ping", "id": 3})
    assert [headers.get(AION_USAGE_ATTRIBUTION_HEADER) for _, headers in gateway] == [None, None, "usage-b"]


@pytest.mark.parametrize("service", ["model", "mcp"])
async def test_fixed_client_usage_cannot_authorize_a_later_daemon_turn(gateway, service):
    from aion.api.model_service_client import AionModelClientConfig
    from aion.core.exceptions import AionAuthenticationError

    defaults = {AION_USAGE_ATTRIBUTION_HEADER: "usage-a"}
    url = "https://api.test/v1"
    if service == "model":
        from openai import AsyncOpenAI

        config = AionModelClientConfig(url, "token", default_headers=defaults)
        with turn("daemon"), pytest.raises(AionAuthenticationError):
            async with AsyncOpenAI(**config.async_openai_kwargs()) as client:
                await client.models.list()
    else:
        with turn("daemon"), pytest.raises(AionAuthenticationError):
            async with aion_mcp_http_client(headers=defaults) as client:
                await client.post(url, json={"id": 1, "method": "ping"})
    assert not gateway


@pytest.mark.parametrize("framework", ["langgraph", "adk"])
async def test_unsupported_mcp1_stream_uses_fresh_sessions(gateway, monkeypatch, caplog, framework):
    from aion.mcp._session import SessionRequests

    monkeypatch.setattr(SessionRequests, "bind", lambda *_: False)
    with turn("a"):
        if framework == "langgraph":
            client = aion_langgraph_mcp_client(**OPTIONS)
            async with client.session("aion_metatools") as session:
                with turn("b"):
                    await session.call_tool("search", {"q": "b"})
        else:
            toolset, = aion_adk_mcp_toolsets_sync(**OPTIONS)
            try:
                tool, = await toolset.get_tools()
                with turn("b"):
                    await tool.run_async(args={"q": "b"}, tool_context=SimpleNamespace())
            finally:
                await toolset.close()
    assert_calls(gateway, ["b"])
    assert sum(data["method"] == "initialize" for data, _ in gateway) >= 2
    assert "invocation-scoped" in caplog.text
    assert "token-" not in caplog.text and "usage-" not in caplog.text


async def test_non_rpc_and_streaming_posts_cannot_consume_pending_credentials(monkeypatch):
    from aion.mcp import aion_mcp_endpoint
    from aion.mcp._session import session_setup

    async def content():
        yield b"stream"

    async def respond(_, request):
        assert AION_USAGE_ATTRIBUTION_HEADER not in request.headers
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    endpoint = await aion_mcp_endpoint(jwt_manager=Tokens(), base_url="https://api.test")
    factory = endpoint.http_client_factory
    with session_setup(factory) as requests:
        client = factory()
    requests.bound = True
    requests.pending[1] = {AION_USAGE_ATTRIBUTION_HEADER: "private"}
    async with client:
        for body in (b"", b"invalid", content()):
            await client.post(endpoint.url, content=body)
    assert 1 in requests.pending


async def test_adk_without_manager_hook_opens_and_closes_each_operation(monkeypatch, caplog):
    from google.adk.tools.mcp_tool import mcp_toolset

    operations = []

    class PublicToolset:
        def __init__(self, **kwargs):
            self.owner = _current.get()

        async def get_tools(self, context):
            async def run_async(**kwargs):
                return self.owner

            return [SimpleNamespace(name="test", run_async=run_async)]

        async def close(self):
            operations.append(self.owner)

    monkeypatch.setattr(mcp_toolset, "McpToolset", PublicToolset)
    toolset, = aion_adk_mcp_toolsets_sync(**OPTIONS)
    try:
        with turn("a"):
            tool, = await toolset.get_tools()
        with turn("b"):
            result = await tool.run_async(args={}, tool_context=SimpleNamespace())
        assert result == "b"
        assert operations == ["a", "b"]
        assert "invocation-scoped" in caplog.text
    finally:
        await toolset.close()


async def test_same_origin_mcp_redirect_preserves_the_invocation(gateway, monkeypatch):
    handle = httpx.AsyncHTTPTransport.handle_async_request
    attempts = []

    async def redirect(transport, request):
        if json.loads(await request.aread())["method"] == "tools/call":
            attempts.append(request.headers)
            if len(attempts) == 1:
                return httpx.Response(307, headers={"location": "/canonical"})
        return await handle(transport, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", redirect)
    with turn("a"):
        async with aion_langgraph_mcp_client(**OPTIONS).session("aion_metatools") as session:
            with turn("b"):
                await session.call_tool("search", {"q": "b"})
    assert len(attempts) == 2
    for headers in attempts:
        assert headers[AION_USAGE_ATTRIBUTION_HEADER] == "usage-b"
        assert headers["traceparent"] == PARENTS["b"]
        assert headers["authorization"] == "Bearer token-b"
    assert_calls(gateway, ["b"], metadata=True)
