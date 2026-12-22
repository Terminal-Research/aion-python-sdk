"""Trace propagation at the model service and MCP gateway boundaries."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar

import httpx
import pytest
from opentelemetry import baggage, context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from aion.api.model_service_client import AionModelClientConfig, aion_model_request_headers
from aion.core.a2a.extensions.traceability import TraceabilityExtensionV1, TraceStateEntry
from aion.core.constants import TRACEABILITY_EXTENSION_URI_V1
from aion.core.runtime.context import AionRuntimeContext, AionRuntimeExtensions, ForwardedAttribution
from aion.mcp import aion_mcp_authorization_headers
from aion.mcp.endpoints import aion_mcp_http_client

FIRST = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
SECOND = "00-1234567890abcdef1234567890abcdef-abcdef0123456789-00"


@contextmanager
def active(parent):
    carrier = {"traceparent": parent, "tracestate": "vendor=test"}
    incoming = TraceContextTextMapPropagator().extract(carrier)
    token = context.attach(baggage.set_baggage("private", "omitted", context=incoming))
    try:
        yield
    finally:
        context.detach(token)


def test_explicit_model_trace_wins_without_mixing_state_or_casing():
    with active(FIRST):
        assert aion_model_request_headers({"TraceParent": SECOND}) == {"TraceParent": SECOND}
        assert aion_model_request_headers({"X-Custom": "value"}) == {
            "X-Custom": "value", "traceparent": FIRST, "tracestate": "vendor=test",
        }


def test_scoped_model_tracing_stops_at_redirect_to_another_origin(monkeypatch):
    seen = []

    def handle(_, request):
        seen.append(request.headers)
        if len(seen) == 1:
            return httpx.Response(307, headers={"location": "https://other.test/models"})
        return httpx.Response(200)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    config = AionModelClientConfig("https://model.test/v1", "token")
    with config.openai_kwargs()["http_client"] as client, active(FIRST):
        client.get("https://model.test/v1/models", headers={"Aion-Usage-Attribution": "opaque-stage"})
    assert seen[0]["Aion-Usage-Attribution"] == "opaque-stage"
    assert "Aion-Usage-Attribution" not in seen[1]
    assert seen[0]["traceparent"] == FIRST
    assert seen[0]["tracestate"] == "vendor=test"
    assert "traceparent" not in seen[1] and "tracestate" not in seen[1]


@pytest.mark.parametrize("target", ["model", "mcp"])
async def test_shared_clients_resolve_traces_at_send_time(monkeypatch, target):
    seen = {}
    stage = ContextVar("stage", default=None)
    monkeypatch.setattr("aion.api.callback_attribution.get_aion_runtime_context", stage.get)

    async def handle(_, request):
        await asyncio.sleep(0)
        seen[request.url.path] = request.headers
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    if target == "model":
        config = AionModelClientConfig("https://api.test/v1", "token")
        client = config.async_openai_kwargs()["http_client"]
    else:
        client = aion_mcp_http_client(headers=aion_mcp_authorization_headers("token"))

    async def send(path, parent):
        token = stage.set(AionRuntimeContext(callback_attribution=ForwardedAttribution("opaque-" + path)))
        try:
            with active(parent):
                async with client.stream(
                    "POST", "https://api.test/" + path, headers={"Baggage": "private=discard"}
                ) as response:
                    await response.aread()
        finally:
            stage.reset(token)

    async with client:
        await asyncio.gather(send("one", FIRST), send("two", SECOND))
        await client.post("https://api.test/three")
    for path, parent in (("/one", FIRST), ("/two", SECOND)):
        assert seen[path].get_list("Aion-Usage-Attribution") == ["opaque-" + path[1:]]
        assert seen[path].get_list("traceparent") == [parent]
        assert seen[path]["tracestate"] == "vendor=test"
        assert "baggage" not in seen[path]
    assert "Aion-Usage-Attribution" not in seen["/three"]
    assert "traceparent" not in seen["/three"] and "tracestate" not in seen["/three"]


@pytest.mark.parametrize("parent", [FIRST, "malformed", "00-" + "0" * 32 + "-1234567890abcdef-01"])
def test_runtime_trace_without_an_active_span(monkeypatch, parent):
    runtime = AionRuntimeContext(extensions=AionRuntimeExtensions({
        TRACEABILITY_EXTENSION_URI_V1: TraceabilityExtensionV1(
            traceparent=parent,
            tracestate=[TraceStateEntry(key="one", value="first"), TraceStateEntry(key="two", value="second")],
            baggage={"private": "omitted"},
        ),
    }))
    monkeypatch.setattr("aion.api.callback_attribution.get_aion_runtime_context", lambda: runtime)
    expected = {"traceparent": FIRST, "tracestate": "one=first,two=second"} if parent == FIRST else {}
    assert aion_model_request_headers() == expected
    assert aion_mcp_authorization_headers("token", context=runtime) == {"Authorization": "Bearer token", **expected}
    with active(SECOND):
        assert aion_model_request_headers()["traceparent"] == SECOND
        assert aion_mcp_authorization_headers("token")["traceparent"] == SECOND


async def test_mcp_discovery_snapshot_is_not_pinned_to_the_adapter(monkeypatch):
    from unittest.mock import AsyncMock

    from aion.mcp import aion_mcp_endpoint

    seen = []

    async def handle(_, request):
        seen.append(request.headers)
        if len(seen) == 1:
            return httpx.Response(307, headers={"location": "https://other.test/mcp"})
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    with active(FIRST):
        endpoint = await aion_mcp_endpoint(
            jwt_manager=AsyncMock(get_token=AsyncMock(return_value="token")),
            base_url="https://api.test",
        )
        assert endpoint.headers["traceparent"] == FIRST
        config = endpoint.as_langchain_config()
    async with config["httpx_client_factory"](headers=config["headers"]) as client:
        with active(SECOND):
            await client.post(endpoint.url, follow_redirects=True)
        await client.post(endpoint.url)
    assert seen[0]["traceparent"] == SECOND
    assert seen[0]["tracestate"] == "vendor=test"
    for headers in seen[1:]:
        assert "traceparent" not in headers and "tracestate" not in headers


async def test_explicit_mcp_trace_wins_over_the_current_span(monkeypatch):
    from aion.mcp import AionMcpEndpoint

    async def handle(_, request):
        assert request.headers.get_list("traceparent") == [SECOND]
        assert "tracestate" not in request.headers
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    endpoint = AionMcpEndpoint("docs", "https://api.test/mcp", headers={"TraceParent": SECOND})
    config = endpoint.as_langchain_config()
    async with config["httpx_client_factory"](headers=config["headers"]) as client:
        with active(FIRST):
            await client.post(endpoint.url)


def test_orphaned_explicit_state_does_not_override_active_trace_state():
    with active(FIRST):
        assert aion_model_request_headers({"TraceState": "orphan=value"}) == {
            "traceparent": FIRST, "tracestate": "vendor=test",
        }


async def test_change_to_generated_parent_is_an_explicit_override(monkeypatch):
    async def capture(_, request):
        assert request.headers["traceparent"] == SECOND
        assert "tracestate" not in request.headers
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", capture)
    with active(FIRST):
        headers = aion_mcp_authorization_headers("token")
        headers["traceparent"] = SECOND
        async with aion_mcp_http_client(headers=headers) as client:
            await client.post("https://api.test/mcp")


def test_malformed_http_parent_cannot_keep_its_state():
    with active(FIRST):
        assert aion_model_request_headers({"TraceParent": "bad", "tracestate": "stale=yes"}) == {
            "traceparent": FIRST, "tracestate": "vendor=test",
        }


def test_model_callback_preserves_unrelated_repeated_headers():
    from aion.api.model_service_client import aion_model_request_hook

    request = httpx.Request("POST", "https://api.test/v1", headers=[
        ("X-Tag", "one"), ("X-Tag", "two"), ("Aion-Caller-Id", "retired"),
    ])
    aion_model_request_hook(request, base_url="https://api.test")
    assert request.headers.get_list("X-Tag") == ["one", "two"]
    assert "Aion-Caller-Id" not in request.headers
