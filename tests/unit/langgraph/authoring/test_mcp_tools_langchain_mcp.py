"""Tests for loading Aion MCP tools through ``langchain.mcp`` on mcp 2.

``langchain.mcp`` needs FastMCP, which needs mcp 2, while the development
environment holds mcp 1 for ``langchain-mcp-adapters``. These tests run in the
environment ``make tests-mcp2`` builds and are skipped elsewhere. Each serves a
real FastMCP server on localhost at the URL the SDK derives for the global
metatools capability.
"""

from __future__ import annotations

import asyncio
import importlib.util
import socket
import warnings
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

# Checked without importing langchain.mcp, whose import warns that it is in
# beta: the SDK imports it with that warning suppressed, and a test asserts so.
if importlib.util.find_spec("fastmcp") is None or importlib.util.find_spec(
    "langchain.mcp"
) is None:
    pytest.skip("langchain.mcp needs langchain 1.4+ with mcp 2", allow_module_level=True)

import uvicorn  # noqa: E402
from fastmcp import FastMCP  # noqa: E402
from langchain_core._api import LangChainBetaWarning  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402

from aion.api.control_plane import CapabilityReference  # noqa: E402
from aion.core.exceptions import AionDaemonIdentityRequired  # noqa: E402
from aion.langgraph.authoring.mcp import load_aion_mcp_tools  # noqa: E402

GLOBAL_MCP_PATH = "/mcp/capabilities/mcp.aion.metatools"


class FakeAsyncTokenManager:
    """Async token manager that returns a fixed token."""

    async def get_token(self) -> str:
        """Return the configured token."""
        return "jwt-token"


@asynccontextmanager
async def serving(app) -> AsyncIterator[str]:
    """Serve ``app`` on a free localhost port and yield its base URL."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            if task.done():
                task.result()
            await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        await task
        sock.close()


def recording_headers(app, seen: list[dict[str, str]]):
    """Wrap an ASGI app so the headers of each HTTP request are recorded."""

    async def wrapped(scope, receive, send):
        if scope["type"] == "http":
            seen.append({k.decode(): v.decode() for k, v in scope["headers"]})
        await app(scope, receive, send)

    return wrapped


async def test_tools_load_and_call_through_langchain_mcp() -> None:
    """Verify tools keep their names and reach the endpoint with its credentials."""
    server = FastMCP("aion")

    @server.tool
    def echo(text: str) -> str:
        """Return the text."""
        return f"echo: {text}"

    seen: list[dict[str, str]] = []
    app = recording_headers(server.http_app(path=GLOBAL_MCP_PATH), seen)
    async with serving(app) as base_url:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            tools = await load_aion_mcp_tools(
                capability_references=[CapabilityReference.global_mcp()],
                jwt_manager=FakeAsyncTokenManager(),
                base_url=base_url,
            )
        assert [tool.name for tool in tools] == ["echo"]
        result = await tools[0].ainvoke({"text": "hello"})

    assert "echo: hello" in str(result)
    assert not [w for w in caught if issubclass(w.category, LangChainBetaWarning)]
    assert seen
    assert all(headers["authorization"] == "Bearer jwt-token" for headers in seen)


async def test_missing_daemon_identity_is_raised_through_langchain_mcp() -> None:
    """Verify the callback error survives the FastMCP transport."""

    async def refuse(scope, receive, send):
        if scope["type"] == "lifespan":
            while (await receive())["type"] != "lifespan.shutdown":
                await send({"type": "lifespan.startup.complete"})
            await send({"type": "lifespan.shutdown.complete"})
            return
        response = JSONResponse(
            {
                "error": {
                    "code": "daemon_identity_required",
                    "type": "configuration_error",
                    "resourceType": "deployment",
                    "resourceId": "deployment-id",
                }
            },
            status_code=403,
        )
        await response(scope, receive, send)

    async with serving(refuse) as base_url:
        with pytest.raises(AionDaemonIdentityRequired):
            await load_aion_mcp_tools(
                capability_references=[CapabilityReference.global_mcp()],
                jwt_manager=FakeAsyncTokenManager(),
                base_url=base_url,
            )


async def test_mcp2_concurrent_invocations_use_their_own_credentials_and_trace(monkeypatch):
    """Exercise the actual FastMCP transport, with only HTTP responses simulated."""
    import json
    from contextvars import ContextVar

    import httpx2
    from opentelemetry import baggage, context
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    from aion.core.constants import AION_USAGE_ATTRIBUTION_HEADER
    from aion.core.runtime.context import AionRuntimeContext, AionRuntimeContextRegistry, ForwardedAttribution

    caller = ContextVar("current", default="startup")
    parents = {key: f"00-{index:032x}-{index:016x}-01" for index, key in enumerate(("a", "b"), 1)}
    calls = {}
    maintenance = []

    class Tokens:
        async def get_token(self):
            return "token-" + caller.get()

    def runtime():
        return AionRuntimeContext(callback_attribution=ForwardedAttribution("usage-" + caller.get()))

    async def respond(_, request):
        if request.method != "POST":
            maintenance.append(request.headers)
            return httpx2.Response(405)
        data = json.loads(request.content)
        params = data.get("params") or {}
        method = data["method"]
        if method == "server/discover":
            return httpx2.Response(404)
        if method == "initialize":
            result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "test", "version": "1"}}
        elif method.startswith("notifications/"):
            return httpx2.Response(202)
        elif method == "tools/list":
            result = {"tools": [{"name": "echo", "description": "Echo",
                                 "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}]}
        else:
            assert method == "tools/call"
            calls[params["arguments"]["text"]] = (request.headers, params["_meta"])
            await asyncio.sleep(0)
            result = {"content": [{"type": "text", "text": "ok"}]}
        headers = {"mcp-session-id": "test-session"} if method == "initialize" else {}
        return httpx2.Response(200, headers=headers, json={"jsonrpc": "2.0", "id": data["id"], "result": result})

    monkeypatch.setattr(AionRuntimeContextRegistry, "get_current_context", runtime)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", respond)
    tool, = await load_aion_mcp_tools(
        capability_references=[CapabilityReference.global_mcp()], jwt_manager=Tokens(), base_url="https://api.test",
    )

    async def invoke(key):
        caller.set(key)
        trace = TraceContextTextMapPropagator().extract({"traceparent": parents[key], "tracestate": f"vendor={key}"})
        token = context.attach(baggage.set_baggage("private", "omitted", context=trace))
        try:
            await tool.ainvoke({"text": key})
        finally:
            context.detach(token)

    await asyncio.gather(invoke("a"), invoke("b"))
    assert maintenance
    for headers in maintenance:
        assert AION_USAGE_ATTRIBUTION_HEADER not in headers and "traceparent" not in headers
    for key, parent in parents.items():
        headers, meta = calls[key]
        assert headers["authorization"] == f"Bearer token-{key}"
        assert headers[AION_USAGE_ATTRIBUTION_HEADER] == f"usage-{key}"
        assert headers["traceparent"] == meta["traceparent"] == parent
        assert headers["tracestate"] == meta["tracestate"] == f"vendor={key}"
        assert "baggage" not in headers and "baggage" not in meta


async def test_mcp2_invocation_resumption_preserves_caller(monkeypatch):
    import json
    import httpx2
    from mcp import ClientSession, types
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.message import ClientMessageMetadata

    from aion.core.constants import AION_USAGE_ATTRIBUTION_HEADER
    from aion.core.runtime.context import AionRuntimeContext, AionRuntimeContextRegistry, ForwardedAttribution
    from aion.mcp import aion_mcp_endpoint

    seen = []

    async def respond(_, request):
        if request.method == "GET":
            seen.append(request.headers)
            return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                                   text='event: message\ndata: {"jsonrpc":"2.0","id":9,"result":{}}\n\n')
        data = json.loads(request.content)
        if data["method"] == "notifications/initialized":
            return httpx2.Response(202)
        result = {"protocolVersion": data["params"]["protocolVersion"], "capabilities": {},
                  "serverInfo": {"name": "test", "version": "1"}}
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": data["id"], "result": result})

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", respond)
    endpoint = await aion_mcp_endpoint(jwt_manager=FakeAsyncTokenManager(), base_url="https://api.test")
    async with (
        endpoint.http_client_factory() as client,
        streamable_http_client(endpoint.url, http_client=client) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()
        current = AionRuntimeContext(callback_attribution=ForwardedAttribution("resuming"))
        monkeypatch.setattr(AionRuntimeContextRegistry, "get_current_context", lambda: current)
        await session.send_request(types.PingRequest(), types.EmptyResult,
                                   metadata=ClientMessageMetadata(resumption_token="evt"))
    assert seen[0]["last-event-id"] == "evt"
    assert seen[0][AION_USAGE_ATTRIBUTION_HEADER] == "resuming"
