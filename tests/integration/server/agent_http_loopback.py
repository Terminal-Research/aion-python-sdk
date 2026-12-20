"""Live localhost contract check. With a private, empty directory as DIR, run:

    python -m tests.integration.server.agent_http_loopback DIR
    sbt "Test / runMain exchange.terminal.aion.api.module.aion.deployment.AgentHttpLoopback DIR"

Start these in the SDK and API repositories respectively. The API uses synthetic
registrations, session keys and spend decisions. No live Aion service is used.
"""

import asyncio
import json
import os
import socket
import statistics
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from aion.api.callback_attribution import callback_headers
from aion.api.gql import AionGqlContextClient
from aion.core.exceptions import PublicUrlUnavailableError
from aion.core.runtime import AionRuntimeContext, public_url
from aion.core.runtime.public_urls import bind_public_urls, unbind_public_urls
from aion.proxy.handlers import RequestHandler
from aion.server.auth import TokenVerifier, get_http_invocation
from aion.server.core.app import public_urls as runtime
from aion.server.core.middlewares.auth import AionAuthMiddleware
from tests.unit.support.tokens import ControlPlane


@asynccontextmanager
async def serve(app, sock=None):
    listener = sock or socket.socket()
    if sock is None:
        listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", lifespan="off"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        while not server.started:
            if task.done():
                await task
                raise RuntimeError("Loopback listener failed")
            await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        server.should_exit = True
        await task


class Agent:
    def __init__(self, index):
        self.index = index
        self.reads = 0
        self.first_chunk = asyncio.Event()
        self.release = asyncio.Event()

    async def route(self, request):
        self.reads += 1
        path = request.path_params["path"]
        if path == "legacy":
            assert request.headers["authorization"] and request.headers["aion-usage-attribution"]
            return Response("ignored")
        invocation = get_http_invocation(request)
        if invocation.status == "verified":
            assert callback_headers()["Aion-Usage-Attribution"]
            assert "cookie" not in request.headers
        if path == "protected" and not invocation.workspace_membership_verified:
            return Response(status_code=403)
        if path == "upload":
            data = bytearray()
            async for chunk in request.stream():
                data.extend(chunk)
                self.first_chunk.set()
            return Response(bytes(data))
        if path == "events":
            async def events():
                yield b"data: first\n\n"
                await self.release.wait()
                yield b"data: last\n\n"
            return StreamingResponse(events(), media_type="text/event-stream")
        if path == "cold":
            await asyncio.sleep(36)
        if path.isdigit():
            return Response("unavailable", status_code=int(path), headers={"Set-Cookie": "agent=1"})
        if path == "broken":
            async def broken():
                yield b"partial"
                await asyncio.sleep(0.1)
                raise RuntimeError("Simulated transport failure")
            return StreamingResponse(broken())
        return JSONResponse([self.index, invocation.status, invocation.workspace_membership_verified,
                             invocation.caller.principal.type if invocation.caller else None])


async def run(directory):
    os.environ.pop("DEPLOYMENT_ID", None)
    (directory / "stable").write_text("0")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        (directory / "port").write_text(str(listener.getsockname()[1]))
        async with asyncio.timeout(150):
            while not (directory / "config").exists():
                await asyncio.sleep(0.05)
        config = json.loads((directory / "config").read_text())
        agents = [Agent(0), Agent(1)]
        async with AsyncExitStack() as stack:
            http = await stack.enter_async_context(httpx.AsyncClient(timeout=55, trust_env=False))
            handlers = []
            for index, agent in enumerate(agents):
                verifier = TokenVerifier(ControlPlane(config["jwks"]).key_source(), issuer="test-issuer",
                                         invocation_audience=config["clients"][index])
                await verifier.load()
                routes = [Route("/{path:path}", agent.route, methods=["GET", "POST"])]
                auth = Middleware(AionAuthMiddleware, verifier=verifier, application_routes=routes,
                                  agent_key="support", version_id=config["versions"][index])
                app = Starlette(routes=routes, middleware=[auth])
                address = await stack.enter_async_context(serve(app))
                handlers.append(RequestHandler({"support": address}, http))

            async def forward(request):
                parts = request.path_params
                return await handlers[parts["index"]].forward_request("support", parts["path"], request)

            edge = Route("/team/{index:int}/agents/support/{path:path}", forward, methods=["GET", "POST"])
            await stack.enter_async_context(serve(Starlette(routes=[edge]), listener))
            await exercise(directory, config, http, agents)


async def exercise(directory, config, http, agents):
    control = f"http://localhost:{config['port']}"
    proxy = f"http://127.0.0.1:{config['port']}"
    member = {"Authorization": "Bearer " + config["member"]}
    settings = SimpleNamespace(has_credentials=True, gql_url=control + "/graphql", client_id=config["clients"][0])
    manager = AsyncMock()
    manager.get_token.return_value = "local-version"

    def client():
        return AionGqlContextClient(settings.client_id, "synthetic", manager, settings.gql_url, "ws://localhost/ws")

    async def measure(label):
        queries, sessions = [], []
        async with client() as sdk:
            try:
                for _ in range(11):
                    start = time.monotonic()
                    assert await sdk.get_runtime_public_urls()
                    queries.append(time.monotonic() - start)
                    start = time.monotonic()
                    assert (await http.get(control + "/auth", headers=member)).status_code == 204
                    sessions.append(time.monotonic() - start)
            finally:
                await sdk.client.http_client.aclose()
        print(label, "median ms (GraphQL, session)", *(round(statistics.median(x[1:]) * 1000, 2)
                                                      for x in (queries, sessions)), flush=True)

    path = "reports/a b?part=1&part=2"
    resolver = runtime.RuntimePublicUrls("support")
    with patch.object(runtime, "api_settings", settings), patch.object(runtime, "AionGqlContextClient", client):
        bind_public_urls(resolver)
        try:
            stable = await AionRuntimeContext().public_url(path)
            pin = await public_url(path, target="version")
            direct = await public_url("catalog", target="version", mode="direct")
            try:
                await public_url(path, mode="direct")
                raise AssertionError("Unexpected remote alias")
            except PublicUrlUnavailableError:
                pass
        finally:
            unbind_public_urls(resolver)
            await resolver.close()

    assert agents[0].reads == agents[1].reads == 0
    assert stable.endswith("/agents/support/reports/a%20b?part=1&part=2")
    assert urlsplit(direct).path == "/team/0/agents/support/catalog"
    assert (await http.get(direct)).json() == [0, "absent", False, None]
    assert (await http.get(direct.replace("catalog", "protected"))).status_code == 403
    preview = stable.replace("https://app.example", proxy)
    fixed = pin.replace("https://app.example", proxy)
    raw = preview.split("/reports/")[0].replace("/preview/", "/")
    assert (await http.get(raw + "/catalog")).json() == [0, "verified", False, "ExternalAnonymous"]
    assert (await http.get(raw + "/protected", headers=member)).status_code == 403
    for choice in (0, 1, 0, -1, 0):
        (directory / "stable").write_text(str(choice))
        selected = await http.get(preview, headers=member)
        if choice == -1:
            assert selected.status_code == 404
        else:
            assert selected.json() == [choice, "verified", True, "AionUser"]
        assert (await http.get(fixed, headers=member)).json() == [0, "verified", True, "AionUser"]
    reads = agents[0].reads
    (directory / "revoked").touch()
    assert (await http.get(preview, headers=member)).status_code == 403
    (directory / "revoked").unlink()
    assert agents[0].reads == reads
    for status in (404, 410, 503):
        response = await http.get(raw + "/" + str(status))
        assert response.status_code == status and response.text == "unavailable"
        assert "set-cookie" not in response.headers
    assert agents[0].reads == reads + 3
    assert (await http.get(raw + "/legacy")).text == "ignored"

    async def upload():
        yield b"\x00first"
        await asyncio.wait_for(agents[0].first_chunk.wait(), 5)
        yield b"\xfflast"

    assert (await http.post(raw + "/upload", content=upload())).content == b"\x00first\xfflast"
    await measure("Idle")
    async with http.stream("GET", raw + "/events") as first, http.stream("GET", raw + "/events") as second:
        streams = [first.aiter_lines(), second.aiter_lines()]
        for stream in streams:
            assert await anext(stream) == "data: first"
        assert (await http.get(raw + "/catalog")).status_code == 503
        await measure("At capacity")
        agents[0].release.set()
        for stream in streams:
            assert [line async for line in stream] == ["", "data: last", ""]
    await asyncio.sleep(0.2)
    reads = agents[0].reads
    try:
        await http.get(raw + "/broken")
    except (httpx.RemoteProtocolError, httpx.ReadError):
        pass
    else:
        raise AssertionError("A truncated response was reported as a complete download")
    assert agents[0].reads == reads + 1
    print("Starting 36-second cold response", flush=True)
    assert (await http.get(raw + "/cold")).status_code == 200
    print("Loopback checks passed", flush=True)


if __name__ == "__main__":
    work = Path(sys.argv[1])
    try:
        asyncio.run(run(work))
    finally:
        (work / "done").touch()
