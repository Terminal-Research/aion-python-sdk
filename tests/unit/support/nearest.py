"""Loopback resolution and MCP ingress with account-specific tools on one Version."""

import asyncio
import socket
from contextlib import asynccontextmanager

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from tests.unit.mcp.test_resolution import ID

KEY = "mcp.analytics"
TARGETS = {"startup": ID, "A": "41e74396-2ade-4de5-bf75-d4dc06b6ad77", "B": "0c24b75a-75f6-4df2-95d9-b6f4c0de2ec7"}


class Gateway:
    def __init__(self):
        self.resolutions = []
        self.initializations = []
        self.listings = []
        self.calls = []
        self.accounts = {}
        self.failure = None
        self.age = 60

    async def handle(self, request: Request):
        payload = await request.json()
        carrier = request.headers.get("aion-usage-attribution", "startup")
        account = self.accounts.get(carrier, carrier.split("-")[0])
        destination = TARGETS[account]
        path = f"/environments/{destination}/mcp/capabilities/{KEY}"
        if request.url.path == "/capabilities/resolve":
            self.resolutions.append(carrier)
            assert payload == {"keys": [KEY]} and request.query_params["kind"] == "McpServer"
            return JSONResponse({"results": [{"key": KEY, "status": "resolved", "scope": "ion", "kind": "McpServer",
                                              "subject": {"kind": "Environment", "id": destination}, "path": path}],
                                 "reuse": {"maxAgeSeconds": self.age}})
        assert request.headers["authorization"].startswith("Bearer ")
        assert request.url.path == path, (request.url.path, path)
        method = payload["method"]
        if method.startswith("notifications/"):
            return Response(status_code=202)
        reply = {"jsonrpc": "2.0", "id": payload["id"]}
        if method == "server/discover":
            return JSONResponse({**reply, "error": {"code": -32601, "message": "unsupported"}})
        if method == "initialize":
            self.initializations.append(carrier)
            result = {"protocolVersion": payload["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "demo", "version": "1.0"}}
        elif method == "tools/list":
            self.listings.append(carrier)
            result = {"tools": [{"name": "report", "description": f"Read {account}",
                                 "inputSchema": {"type": "object", "properties": {
                                     "query": {"type": "string", "description": account}}}}]}
        elif method == "tools/call":
            self.calls.append(carrier)
            if self.failure:
                return JSONResponse({**reply, "error": {"code": self.failure, "message": "rejected"}})
            result = {"content": [{"type": "text", "text": f"result-{account}"}]}
        else:
            raise AssertionError(method)
        return JSONResponse({**reply, "result": result})


@asynccontextmanager
async def gateway():
    api = Gateway()
    app = Starlette(routes=[Route("/{path:path}", api.handle, methods=["POST"])])
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(0.01)
        api.url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        yield api
    finally:
        server.should_exit = True
        await task
        sock.close()
