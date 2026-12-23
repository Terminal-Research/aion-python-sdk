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
            assert set(request.cookies) <= {"__Host-palette", "__Host-settings"}
        if path.startswith("dashboard/"):
            if not invocation.is_authenticated_user:
                return Response(status_code=403)
            if path == "dashboard/style.css":
                return Response("body {color: rgb(12, 34, 56)}", media_type="text/css")
            if path == "dashboard/submit":
                if not invocation.workspace_membership_verified:
                    return Response(status_code=403)
                return Response(status_code=303, headers={"Location": "./saved"})
            if path == "dashboard/saved":
                return Response("Saved", media_type="text/plain")
            if path == "dashboard/data":
                return JSONResponse([self.index, invocation.workspace_membership_verified, request.cookies])
            page = Response("""<!doctype html><title>Weekly support report</title>
                <link rel="stylesheet" href="style.css"><h1>Weekly support report</h1>
                <form method="post" action="submit"><button>Save</button></form>
                <script>fetch("data").then(r => r.json()).then(([version, member, cookies]) => {
                    document.title = [version, member, cookies["__Host-palette"], cookies["__Host-settings"]].join(",");
                })</script>""", media_type="text/html")
            page.set_cookie("__Host-palette", "blue", secure=True)
            page.set_cookie("__Host-settings", "compact", secure=True, httponly=True)
            page.set_cookie("site", "ignored", domain="aionapp.ai", secure=True)
            return page
        if path == "signed-in" and not invocation.is_authenticated_user:
            return Response(status_code=403)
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


async def exercise_apps(directory, config, http, settings, client):
    """Route hosted aliases to synthetic SDK listeners without external DNS."""
    (directory / "hosted").touch()
    resolver = runtime.RuntimePublicUrls("support")
    with patch.object(runtime, "api_settings", settings), patch.object(runtime, "AionGqlContextClient", client):
        bind_public_urls(resolver)
        try:
            stable = await public_url("/dashboard/?view=weekly", mode="proxy")
            pin = await AionRuntimeContext().public_url("/dashboard/", mode="proxy", target="version")
        finally:
            unbind_public_urls(resolver)
            await resolver.close()
    assert urlsplit(stable).hostname != urlsplit(pin).hostname
    assert all(urlsplit(link).hostname.startswith("app-") for link in (stable, pin))
    local = f"http://127.0.0.1:{config['port']}"
    portal = {"Origin": "https://app.example"}

    async def login(url):
        host = urlsplit(url).netloc
        start = await http.get(local + "/agents/support/dashboard/", headers={
            "host": host, "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document",
        })
        assert start.status_code == 303
        request = start.headers["location"].split("/")[-1]
        grant = await http.post(local + "/agent-app/authorize", content=request + ":" + "a" * 64,
                                headers={**portal, "host": "api.example", "authorization": "Bearer " + config["member"]})
        assert grant.status_code == 200 and grant.json()["host"] == host
        ticket = {"grant": grant.json()["grant"]}
        headers = {**portal, "host": host, "cookie": start.headers["set-cookie"].split(";")[0]}
        enter = await http.post(local + "/.aion/enter", data=ticket, headers=headers)
        assert enter.status_code == 303
        assert (await http.post(local + "/.aion/enter", data=ticket, headers=headers)).status_code == 403
        session, = [v.split(";")[0] for v in enter.headers.get_list("set-cookie") if v.startswith("__Host-aion-session=")]
        return {"host": host, "cookie": session, "origin": "https://" + host}

    try:
        alias, version = await login(stable), await login(pin)
        root = local + "/agents/support/dashboard/"
        assert (await http.get(root, headers={**alias, "host": version["host"]})).status_code == 401
        for choice in (0, 1, 0):
            (directory / "stable").write_text(str(choice))
            assert (await http.get(root + "data", headers=alias)).json()[:2] == [choice, True]
            assert (await http.get(root + "data", headers=version)).json()[:2] == [0, True]
        page = await http.get(root, headers=alias)
        assert page.status_code == 200 and len(page.headers.get_list("set-cookie")) == 2
        assert (await http.post(root + "submit", headers=alias)).status_code == 303
        (directory / "revoked").touch()
        assert (await http.get(root + "data", headers=alias)).json()[:2] == [0, False]
        assert (await http.post(root + "submit", headers=alias)).status_code == 403
        (directory / "revoked").unlink()
        assert (await http.post(local + "/agent-app/revoke", content="a" * 64,
                                headers={**portal, "host": "api.example"})).status_code == 204
        assert (await http.post(root + "submit", headers=alias)).status_code == 401
        if (directory / "browser").exists():
            (directory / "links").write_text(json.dumps([stable, pin]))
            async with asyncio.timeout(90):
                while not (directory / "browser-done").exists():
                    await asyncio.sleep(0.1)
    finally:
        (directory / "hosted").unlink()
        (directory / "stable").write_text("0")
    print("Hosted app checks passed", flush=True)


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
            for target in ("deployment", "version"):
                try:
                    await public_url(path, mode="proxy", target=target)
                    raise AssertionError("Unexpected browser app origin for a remote runtime")
                except PublicUrlUnavailableError:
                    pass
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
    # Raw HTTP clients have their own API route. SDK browser links never use it.
    base = f"{proxy}/deployments/{config['deployment']}"
    suffix = "/http/agents/support/reports/a%20b?part=1&part=2"
    served = base + suffix
    served_pin = f"{base}/versions/{config['versions'][0]}" + suffix
    assert served.endswith("/agents/support/reports/a%20b?part=1&part=2")
    raw = served.split("/reports/")[0]
    assert (await http.get(raw + "/catalog")).json() == [0, "verified", False, "ExternalAnonymous"]
    assert (await http.get(raw + "/protected", headers=member)).status_code == 403
    for choice in (0, 1, 0, -1, 0):
        (directory / "stable").write_text(str(choice))
        selected = await http.get(preview, headers=member)
        content = await http.get(served)
        if choice == -1:
            assert selected.status_code == content.status_code == 404
        else:
            assert selected.json() == [choice, "verified", True, "AionUser"]
            assert content.json() == [choice, "verified", False, "ExternalAnonymous"]
        assert (await http.get(fixed, headers=member)).json() == [0, "verified", True, "AionUser"]
        assert (await http.get(served_pin, headers=member)).json() == [0, "verified", False, "AionUser"]
    root = preview.split("/reports/")[0]
    assert (await http.get(root + "/protected", headers=member)).status_code == 200
    assert (await http.get(raw + "/signed-in", headers=member)).status_code == 200
    assert (await http.get(raw + "/signed-in")).status_code == 403
    reads = agents[0].reads
    (directory / "revoked").touch()
    assert (await http.get(root + "/signed-in")).status_code == 401
    assert agents[0].reads == reads
    for link in (root, fixed.split("/reports/")[0]):
        assert (await http.get(link + "/signed-in", headers=member)).json() == [0, "verified", False, "AionUser"]
        assert (await http.get(link + "/protected", headers=member)).status_code == 403
    assert agents[0].reads == reads + 4
    (directory / "revoked").unlink()
    assert (await http.get(root + "/protected", headers=member)).status_code == 200
    reads = agents[0].reads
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
    await exercise_apps(directory, config, http, settings, client)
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
