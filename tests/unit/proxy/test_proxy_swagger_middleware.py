"""The proxy's Swagger fix: an agent's docs and schema point at the proxy; everything else passes as sent."""

import asyncio

from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from aion.core.deployment import RUNTIME_ATTEMPT_HEADER
from aion.proxy.middlewares.swagger import ProxySwaggerUIFixMiddleware

DOCS = '<script>SwaggerUIBundle({url: "/openapi.json"})</script>'


def _agent_behind(middleware=ProxySwaggerUIFixMiddleware):
    async def openapi(request):
        return JSONResponse({"openapi": "3.1.0", "servers": [{"url": "/"}]}, headers={RUNTIME_ATTEMPT_HEADER: "attempt-1"})

    async def docs(request):
        return HTMLResponse(DOCS)

    async def rpc(request):
        return JSONResponse({"result": "answer"})

    app = Starlette(routes=[
        Route("/agents/{agent_id}/openapi.json", openapi),
        Route("/agents/{agent_id}/docs", docs),
        Route("/agents/{agent_id}/", rpc, methods=["POST"]),
    ])
    return TestClient(middleware(app))


def test_the_schema_names_the_agents_path_behind_the_proxy():
    response = _agent_behind().get("/agents/support/openapi.json")

    assert response.json()["servers"] == [
        {"url": "/agents/support", "description": "Agent: support (via AION Proxy)"}]
    assert response.headers[RUNTIME_ATTEMPT_HEADER] == "attempt-1"
    assert int(response.headers["content-length"]) == len(response.content)


def test_the_docs_page_loads_the_schema_through_the_proxy():
    response = _agent_behind().get("/agents/support/docs")

    assert 'url: "/agents/support/openapi.json"' in response.text
    assert RUNTIME_ATTEMPT_HEADER not in response.headers


def test_a_missing_docs_page_stays_the_agents_404():
    async def missing(request):
        return JSONResponse({"detail": "Not Found"}, status_code=404, headers={RUNTIME_ATTEMPT_HEADER: "attempt-1"})

    app = Starlette(routes=[Route("/agents/{agent_id}/docs", missing)])
    response = TestClient(ProxySwaggerUIFixMiddleware(app)).get("/agents/support/docs")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
    assert response.headers[RUNTIME_ATTEMPT_HEADER] == "attempt-1"


def test_any_other_request_passes_untouched():
    response = _agent_behind().post("/agents/support/", json={})

    assert response.json() == {"result": "answer"}


async def test_a_stream_passes_chunk_by_chunk():
    """Nothing but the docs page and the schema is read whole: a stream's chunks go out as they come."""
    released = asyncio.Event()

    async def events():
        yield b"data: first\n\n"
        await released.wait()
        yield b"data: second\n\n"

    async def app(scope, receive, send):
        await StreamingResponse(events(), media_type="text/event-stream")(scope, receive, send)

    sent = []
    first_out = asyncio.Event()

    async def send(message):
        sent.append(message)
        if message.get("body") == b"data: first\n\n":
            first_out.set()

    async def receive():
        await asyncio.Event().wait()

    scope = {"type": "http", "method": "GET", "path": "/agents/support/stream", "headers": [],
             "asgi": {"version": "3.0", "spec_version": "2.4"}}
    serving = asyncio.ensure_future(ProxySwaggerUIFixMiddleware(app)(scope, receive, send))
    await asyncio.wait_for(first_out.wait(), timeout=5)
    released.set()
    await asyncio.wait_for(serving, timeout=5)

    assert [m.get("body") for m in sent if m["type"] == "http.response.body"][:2] == [
        b"data: first\n\n", b"data: second\n\n"]
