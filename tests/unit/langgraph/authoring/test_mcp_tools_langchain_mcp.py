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
