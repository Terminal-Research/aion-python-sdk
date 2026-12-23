"""RequestHandler forwarding contract -- one test per numbered guarantee.

See ``contract.py`` for the full statement.
"""

import asyncio
from typing import AsyncIterator

import httpx
import pytest
from fastapi import Request
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse

from aion.proxy.exceptions import (
    AgentNotFoundException,
    AgentTimeoutException,
    AgentUnavailableException,
)
from aion.proxy.handlers import RequestHandler

AGENT_ID = "test-agent"
AGENT_URL = "http://agent.local:8001"


def _make_request(
    method: str = "POST",
    body: bytes = b"{}",
    query_string: bytes = b"",
    extra_headers: list[tuple[bytes, bytes]] | None = None,
) -> Request:
    scope = {
        "type": "http",
        "method": method,
        "path": "/",
        "query_string": query_string,
        "headers": [
            (b"host", b"proxy.local"),
            (b"content-type", b"application/json"),
            (b"x-custom-request", b"yes"),
            *(extra_headers or []),
        ],
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


def _make_handler(transport_handler) -> RequestHandler:
    client = httpx.AsyncClient(transport=httpx.MockTransport(transport_handler))
    return RequestHandler({AGENT_ID: AGENT_URL}, client)


async def _collect(response: StreamingResponse) -> list[bytes]:
    return [chunk async for chunk in response.body_iterator]


class _ControlledByteStream(httpx.AsyncByteStream):
    """Expose independently released chunks and record stream closure."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.releases = [asyncio.Event() for _ in chunks]
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for release, chunk in zip(self.releases, self.chunks):
            await release.wait()
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def _asgi_request(body: bytes = b"{}") -> Request:
    """Full ASGI request for tests that drive the response callable directly."""
    delivered = False

    async def receive() -> dict:
        nonlocal delivered
        if delivered:
            return {"type": "http.disconnect"}
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/agents/example/",
            "raw_path": b"/agents/example/",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 50000),
            "server": ("proxy", 8000),
        },
        receive,
    )


# -- G1: streaming relay --------------------------------------------------


async def test_g1_chunks_are_relayed_without_buffering() -> None:
    release = asyncio.Event()

    async def chunks():
        yield b"first"
        await release.wait()
        yield b"second"

    handler = _make_handler(
        lambda request: httpx.Response(200, content=chunks())
    )

    response = await handler.forward_request(AGENT_ID, "", _make_request())
    iterator = response.body_iterator.__aiter__()

    first = await asyncio.wait_for(iterator.__anext__(), timeout=1.0)
    assert first == b"first"
    assert not release.is_set()

    release.set()
    assert await asyncio.wait_for(iterator.__anext__(), timeout=1.0) == b"second"
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(iterator.__anext__(), timeout=1.0)


# -- G2: response header hygiene ------------------------------------------


async def test_g2_framing_and_connection_listed_response_headers_stripped() -> None:
    handler = _make_handler(
        lambda request: httpx.Response(
            200,
            content=b"body",
            headers={
                "connection": "keep-alive, x-hop",
                "content-length": "9999",
                "content-type": "text/event-stream; charset=utf-8",
                "date": "Wed, 12 Aug 2026 00:00:00 GMT",
                "server": "upstream-server",
                "transfer-encoding": "chunked",
                "x-hop": "remove-me",
                "x-upstream": "preserve-me",
            },
        )
    )

    response = await handler.forward_request(AGENT_ID, "", _make_request())

    assert response.headers["content-type"] == "text/event-stream; charset=utf-8"
    assert response.headers["x-upstream"] == "preserve-me"
    for removed in (
        "connection",
        "content-length",
        "date",
        "server",
        "transfer-encoding",
        "x-hop",
    ):
        assert removed not in response.headers


# -- G3: request header hygiene -------------------------------------------


async def test_g3_hop_by_hop_request_headers_are_not_forwarded() -> None:
    seen: dict[str, str | None] = {}

    def transport_handler(request: httpx.Request) -> httpx.Response:
        seen.update(
            {key.lower(): value for key, value in request.headers.items()}
        )
        return httpx.Response(200, content=b"ok")

    handler = _make_handler(transport_handler)
    request = _make_request(
        body=b'{"a": 1}',
        extra_headers=[
            (b"connection", b"keep-alive"),
            (b"keep-alive", b"timeout=5"),
            (b"transfer-encoding", b"gzip, chunked"),
            (b"te", b"trailers"),
            (b"upgrade", b"websocket"),
            (b"proxy-authorization", b"Basic c2VjcmV0"),
        ],
    )

    await handler.forward_request(AGENT_ID, "", request)

    for dropped in (
        "keep-alive",
        "te",
        "upgrade",
        "proxy-authorization",
    ):
        assert dropped not in seen, f"{dropped} was forwarded upstream"
    assert seen["transfer-encoding"] == "chunked"
    assert seen.get("host") != "proxy.local"


async def test_g3_ordinary_request_headers_reach_the_agent() -> None:
    seen: dict[str, str | None] = {}

    def transport_handler(request: httpx.Request) -> httpx.Response:
        seen.update(
            {key.lower(): value for key, value in request.headers.items()}
        )
        return httpx.Response(200, content=b"ok")

    handler = _make_handler(transport_handler)
    request = _make_request(
        extra_headers=[(b"authorization", b"Bearer token-123")]
    )

    await handler.forward_request(AGENT_ID, "", request)

    assert seen["x-custom-request"] == "yes"
    assert seen["content-type"] == "application/json"
    assert seen["authorization"] == "Bearer token-123"


# -- G4: content-length integrity -----------------------------------------


async def test_g4_httpx_frames_the_upload_without_trusting_content_length() -> None:
    seen: dict[str, str | None] = {}

    def transport_handler(request: httpx.Request) -> httpx.Response:
        seen["content-length"] = request.headers.get("content-length")
        seen["transfer-encoding"] = request.headers.get("transfer-encoding")
        assert request.content == body
        return httpx.Response(200, content=b"ok")

    handler = _make_handler(transport_handler)
    body = b'{"hello": "world"}'
    request = _make_request(
        body=body, extra_headers=[(b"content-length", b"99999")]
    )

    await handler.forward_request(AGENT_ID, "", request)

    assert seen["content-length"] is None
    assert seen["transfer-encoding"] == "chunked"


# -- G5: request forwarding fidelity --------------------------------------


async def test_g5_method_body_and_path_forwarded_to_agent_url() -> None:
    seen: dict = {}

    def transport(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["body"] = request.content
        return httpx.Response(200, content=b"ok")

    handler = _make_handler(transport)

    await handler.forward_request(
        AGENT_ID, "some/path", _make_request(body=b'{"a":1}')
    )

    assert seen["method"] == "POST"
    assert seen["url"] == f"{AGENT_URL}/some/path"
    assert seen["body"] == b'{"a":1}'


@pytest.mark.parametrize("path", ["context:get", "contexts:get", "context:delete"])
async def test_g5_a_path_with_a_colon_stays_on_the_agent(path) -> None:
    """A colon in the first segment is part of the path, never a URL scheme."""
    seen: dict = {}

    def transport(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, content=b"ok")

    handler = _make_handler(transport)

    await handler.forward_request(AGENT_ID, path, _make_request(body=b"{}"))

    assert seen["url"] == f"{AGENT_URL}/{path}"


# -- G6: query string forwarding ------------------------------------------


async def test_g6_query_parameters_appended_to_target_url() -> None:
    seen: dict = {}

    def transport(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, content=b"ok")

    handler = _make_handler(transport)

    await handler.forward_request(
        AGENT_ID, "endpoint", _make_request(query_string=b"foo=1&bar=2")
    )

    assert seen["url"] == f"{AGENT_URL}/endpoint?foo=1&bar=2"


# -- G7: unknown agent error ----------------------------------------------


async def test_g7_unknown_agent_raises_not_found() -> None:
    handler = _make_handler(lambda request: httpx.Response(200))

    with pytest.raises(AgentNotFoundException):
        await handler.forward_request("missing", "", _make_request())


# -- G8: connection failure error ------------------------------------------


async def test_g8_connect_error_maps_to_unavailable() -> None:
    def transport(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    handler = _make_handler(transport)

    with pytest.raises(AgentUnavailableException):
        await handler.forward_request(AGENT_ID, "", _make_request())


# -- G9: timeout error -----------------------------------------------------


async def test_g9_timeout_maps_to_timeout_exception() -> None:
    def transport(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    handler = _make_handler(transport)

    with pytest.raises(AgentTimeoutException):
        await handler.forward_request(AGENT_ID, "", _make_request())


# -- G10: mid-stream error propagation --------------------------------------


async def test_g10_mid_stream_error_interrupts_the_downstream_body() -> None:
    async def chunks():
        yield b"first"
        raise httpx.ReadError("connection lost")

    handler = _make_handler(
        lambda request: httpx.Response(200, content=chunks())
    )

    response = await handler.forward_request(AGENT_ID, "", _make_request())

    assert await anext(response.body_iterator) == b"first"
    with pytest.raises(ConnectionError, match="Interrupted response"):
        await anext(response.body_iterator)


# -- G11: upstream connection release --------------------------------------


async def test_g11_downstream_disconnect_closes_upstream_stream() -> None:
    stream = _ControlledByteStream([b"data: {}\n\n"])

    async def upstream(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=stream,
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(upstream)
    ) as client:
        handler = RequestHandler({"example": "http://agent:8001"}, client)
        response = await handler.forward_request(
            "example", "", _asgi_request()
        )
        stream.releases[0].set()

        async def receive() -> dict:
            await asyncio.Future()

        async def send(message: dict) -> None:
            if message["type"] == "http.response.body":
                raise OSError("downstream disconnected")

        with pytest.raises(ClientDisconnect):
            await response(
                {
                    "type": "http",
                    "asgi": {"version": "3.0", "spec_version": "2.4"},
                },
                receive,
                send,
            )

    assert stream.closed


# -- G12: a client that leaves cancels the request to the agent -----------


class _NeverAnswers(httpx.AsyncBaseTransport):
    """An agent that accepts the request and never answers, like a hung or dead one."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        raise AssertionError("unreachable")


def _request_then_disconnect(left: asyncio.Event) -> Request:
    """A request whose client sends its body, then disconnects once ``left`` is set."""
    messages = [{"type": "http.request", "body": b"{}", "more_body": False}]

    async def receive() -> dict:
        if messages:
            return messages.pop(0)
        await left.wait()
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "POST", "path": "/", "query_string": b"", "headers": []}
    return Request(scope, receive)


async def test_g12_a_client_that_leaves_cancels_the_request_to_the_agent() -> None:
    agent = _NeverAnswers()
    handler = RequestHandler({AGENT_ID: AGENT_URL}, httpx.AsyncClient(transport=agent))
    left = asyncio.Event()
    request = _request_then_disconnect(left)

    forwarding = asyncio.ensure_future(handler.forward_request(AGENT_ID, "", request))
    await asyncio.wait_for(agent.started.wait(), timeout=5)
    left.set()
    response = await asyncio.wait_for(forwarding, timeout=5)

    assert agent.cancelled
    assert response.status_code == 499
    assert request.state.logged_elsewhere is True


async def test_g12_a_client_that_stays_gets_the_answer() -> None:
    """Waiting for the agent has no time limit while the client waits too."""
    answered = asyncio.Event()

    async def upstream(request: httpx.Request) -> httpx.Response:
        await answered.wait()
        return httpx.Response(200)

    handler = _make_handler(upstream)
    forwarding = asyncio.ensure_future(handler.forward_request(AGENT_ID, "", _request_then_disconnect(asyncio.Event())))
    await asyncio.sleep(0.05)
    assert not forwarding.done()
    answered.set()
    response = await asyncio.wait_for(forwarding, timeout=5)

    assert response.status_code == 200


# -- G13: no limit on connections to the agents ----------------------------


async def test_g13_the_proxys_client_has_no_connection_limit() -> None:
    import sys

    from aion.proxy.client import ProxyHttpClient

    manager = ProxyHttpClient()
    async with manager.lifespan() as client:
        # httpcore stands for "no limit" with the largest size.
        assert client._transport._pool._max_connections == sys.maxsize


async def test_proxy_waits_for_upstream_demand_and_preserves_encoded_path_and_query():
    seen = asyncio.Event()
    resume = asyncio.Event()
    reads = 0

    async def receive():
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": bytes([reads]), "more_body": reads < 3}

    class Consumer(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            assert request.url.raw_path == b"/a%20b/%3F%23%25?n=1&n=2&x=%2F"
            chunks = []
            async for chunk in request.stream:
                if chunk:
                    chunks.append(chunk)
                    seen.set()
                    await resume.wait()
            assert chunks == [b"\x01", b"\x02", b"\x03"]
            return httpx.Response(204)

    async with httpx.AsyncClient(transport=Consumer()) as client:
        handler = RequestHandler({AGENT_ID: AGENT_URL}, client)
        req = Request(_make_request(query_string=b"n=1&n=2&x=%2F").scope, receive)
        task = asyncio.create_task(handler.forward_request(AGENT_ID, "a b/?#%", req))
        await asyncio.wait_for(seen.wait(), 2)
        assert reads == 1
        resume.set()
        assert (await task).status_code == 204


async def test_client_disconnect_during_upload_stops_forwarding() -> None:
    messages = iter([
        {"type": "http.request", "body": b"partial", "more_body": True},
        {"type": "http.disconnect"},
    ])

    async def receive() -> dict:
        return next(messages)

    handler = _make_handler(lambda _: pytest.fail("The upload did not finish"))
    with pytest.raises(ClientDisconnect):
        await handler.forward_request(AGENT_ID, "", Request(_make_request().scope, receive))


async def test_cookie_setters_stay_separate_and_do_not_follow_the_next_user() -> None:
    cookies = ["__Host-one=a; Secure; Path=/", "__Host-two=b; Secure; Path=/"]
    seen = []

    async def agent(request):
        seen.append(request.headers.get("cookie"))
        return httpx.Response(303, headers=[("set-cookie", value) for value in cookies])

    handler = _make_handler(agent)
    async with handler.http_client:
        first = _make_request(extra_headers=[(b"cookie", b"__Host-one=a")])
        for request in [first, _make_request()]:
            response = await handler.forward_request(AGENT_ID, "report", request)
            assert response.headers.getlist("set-cookie") == cookies
            await response._upstream_response.aclose()
    assert seen == ["__Host-one=a", None]
