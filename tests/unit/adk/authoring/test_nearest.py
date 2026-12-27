"""Real ADK collection against the loopback Aion gateway."""

import asyncio
import gc
import weakref
from contextvars import ContextVar
from types import SimpleNamespace

import pytest
from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from mcp.client.session import ClientSession
from opentelemetry.sdk.trace import TracerProvider
from starlette.responses import Response

from aion.adk.authoring import aion_adk_mcp_toolset
from aion.api import AionCapabilityResolutionError, CapabilityReference
from tests.unit.mcp.test_selection import Version, turn
from tests.unit.support.nearest import Gateway, KEY, gateway


def build(api, **options):
    return aion_adk_mcp_toolset(capability_references=[CapabilityReference.nearest_mcp(key=KEY)],
                                jwt_manager=Version(), base_url=api.url, **options)


def readonly(context, identifier):
    return ReadonlyContext(SimpleNamespace(invocation_id=identifier, aion_runtime_context=context,
                                           session=SimpleNamespace(state={})))


async def test_adk_collection_and_dispatch_with_reused_or_absent_ids():
    async with gateway() as api:
        toolset = build(api, tool_name_prefix="analytics")
        agent = LlmAgent(name="agent", model="gemini-2.0-flash", tools=[toolset])
        try:
            for carrier, identifier in [("A-1", "first"), ("A-2", "second"), ("B-1", "second"), ("A-3", None)]:
                with turn(carrier) as context:
                    current = readonly(context, identifier)
                    tool, = await agent.canonical_tools(current)
                    assert tool.name == tool._get_declaration().name == "analytics_report"
                    assert tool.description == f"Read {carrier[0]}"
                    result = await tool.run_async(args={}, tool_context=SimpleNamespace(runtime_context=context))
                    assert "result-" + carrier[0] in str(result)
                    if carrier == "A-1":
                        stale = tool
                    else:
                        with pytest.raises(AionCapabilityResolutionError):
                            await stale.run_async(args={}, tool_context=SimpleNamespace(runtime_context=context))
            assert api.resolutions == api.listings == ["A-1", "B-1"]
            assert api.calls == ["A-1", "A-2", "B-1", "A-3"]
        finally:
            await toolset.close()
        assert not toolset._selections._live


async def test_reusable_session_releases_opening_turn_and_last_sender_while_idle(monkeypatch):
    ambient = ContextVar("current_request")

    async def use_session(carrier):
        with turn(carrier) as context:
            # A server turn supplies both an ambient context and the explicit
            # context used for discovery. Neither may outlive this task.
            ambient.set(context)
            tool, = await toolset.get_tools(readonly(context, carrier))
            if carrier == "A-2":
                await tool.run_async(args={}, tool_context=SimpleNamespace(runtime_context=context))
            return weakref.ref(context)

    async with gateway() as api:
        toolset = build(api)
        try:
            loop = asyncio.get_running_loop()
            clock = loop.time
            for carrier, elapsed in [("A-1", 3600), ("A-2", 7200)]:
                runtime = await asyncio.create_task(use_session(carrier))
                # Cancelled asyncio deadlines also hold context copies.
                # Drain them without advancing the SDK's selection clock
                # or closing the session. No later turn can mask a leak.
                monkeypatch.setattr(loop, "time", lambda offset=elapsed: clock() + offset)
                drained = asyncio.Event()
                loop.call_soon(drained.set)
                await drained.wait()
                gc.collect()
                assert runtime() is None
            assert api.initializations == api.listings == api.resolutions == ["A-1"]
            assert api.calls == ["A-2"]
        finally:
            await toolset.close()


async def test_cancelling_an_overlapping_call_keeps_the_session_and_next_sender(monkeypatch):
    waiting, release = asyncio.Event(), asyncio.Event()
    calls, cancellations = [], []
    traces, expected = {}, {}
    handle = Gateway.handle
    tracer = TracerProvider().get_tracer(__name__)
    send = ClientSession.send_request

    async def instrumented_send(self, *args, **kwargs):
        # Exercise a recording transport without changing the global tracer.
        # In an isolated MCP 2 task its span starts a different trace.
        with tracer.start_as_current_span("transport"):
            return await send(self, *args, **kwargs)

    async def pause_first_call(self, request):
        message = await request.json()
        carrier = request.headers.get("aion-usage-attribution")
        if message.get("method") == "tools/call":
            query = message["params"]["arguments"]["query"]
            calls.append((query, carrier))
            meta = message["params"].get("_meta", {})
            traces[query] = request.headers.get("traceparent"), meta.get("traceparent")
            if query == "A-1":
                waiting.set()
                await release.wait()
        if message.get("method") == "notifications/cancelled":
            cancellations.append((request.headers.get("authorization"), carrier))
            return Response(status_code=202)
        return await handle(self, request)

    async def call(carrier):
        with turn(carrier) as context, tracer.start_as_current_span(carrier) as span:
            expected[carrier] = f"{span.get_span_context().trace_id:032x}"
            tool, = await toolset.get_tools(readonly(context, carrier))
            result = await tool.run_async(
                args={"query": carrier}, tool_context=SimpleNamespace(runtime_context=context)
            )
            assert "result-A" in str(result)

    monkeypatch.setattr(Gateway, "handle", pause_first_call)
    monkeypatch.setattr(ClientSession, "send_request", instrumented_send)
    async with gateway() as api:
        toolset = build(api)
        first = asyncio.create_task(call("A-1"))
        try:
            async with asyncio.timeout(10):
                await waiting.wait()
                await call("A-2")
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
                release.set()
                await call("A-3")
            assert calls == [("A-1", "A-1"), ("A-2", "A-2"), ("A-3", "A-3")]
            for query, (header, meta) in traces.items():
                assert header and header == meta
                assert header.split("-")[1] == expected[query]
            # MCP 2 can deliver a courtesy cancellation before or after
            # the caller exits. It must never pick up another turn.
            assert all(auth == "Bearer token" and who in ("A-1", None) for auth, who in cancellations)
            assert api.initializations == api.listings == api.resolutions == ["A-1"]
        finally:
            release.set()
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            await toolset.close()


async def test_without_readonly_context_and_inventory_denial(monkeypatch):
    from aion.core.runtime.context.registry import AionRuntimeContextRegistry

    async with gateway() as api:
        toolset = build(api)
        try:
            for carrier in ["A-1", "B-1", "A-2"]:
                with turn(carrier) as context:
                    monkeypatch.setattr(AionRuntimeContextRegistry, "get_current_context", lambda: context)
                    tool, = await toolset.get_tools_with_prefix()
                    assert tool.description == f"Read {carrier[0]}"
                    if carrier == "A-2":
                        api.failure = -32003
                        try:
                            result = await tool.run_async(args={}, tool_context=SimpleNamespace())
                        except Exception as error:
                            assert "rejected" in repr(error)
                        else:
                            assert "error" in result
                        await toolset.get_tools_with_prefix()
            assert api.calls == ["A-2"]
            assert api.resolutions == ["A-1", "B-1", "A-2"]
        finally:
            await toolset.close()


async def test_filters_and_confirmation_are_reapplied():
    async with gateway() as api:
        toolset = build(api, tool_filter=lambda tool, ctx: ctx.show, require_confirmation=True)
        try:
            with turn("A-1") as context:
                request = SimpleNamespace(runtime_context=context, invocation_id="a", show=False)
                assert not await toolset.get_tools_with_prefix(request)
                request.show = True
                tool, = await toolset.get_tools_with_prefix(request)
                approvals = {}
                tc = SimpleNamespace(runtime_context=context, function_call_id="id", tool_confirmation=None,
                                     session=SimpleNamespace(app_name="agent", id="first", user_id="user"),
                                     actions=SimpleNamespace(requested_tool_confirmations=approvals),
                                     request_confirmation=lambda **kw: approvals.update(id=kw))
                result = await tool.run_async(args={}, tool_context=tc)
                assert "confirmation" in str(result)
                assert not api.calls and len(api.listings) == 1
            with turn("B-2") as context:
                request.runtime_context = tc.runtime_context = context
                tc.tool_confirmation = SimpleNamespace(confirmed=True)
                other, = await toolset.get_tools_with_prefix(request)
                with pytest.raises(AionCapabilityResolutionError):
                    await other.run_async(args={}, tool_context=tc)
                assert not api.calls
            with turn("A-2") as context:
                request.runtime_context = tc.runtime_context = context
                original, = await toolset.get_tools_with_prefix(request)
                for call_id, session_id, user in [(None, "first", "user"), ("id", "second", "user"),
                                                  ("id", "first", "other")]:
                    tc.function_call_id, tc.session.id, tc.session.user_id = call_id, session_id, user
                    with pytest.raises(AionCapabilityResolutionError):
                        await original.run_async(args={}, tool_context=tc)
                assert not api.calls
                tc.function_call_id, tc.session.id, tc.session.user_id = "id", "first", "user"
                await original.run_async(args={}, tool_context=tc)
                assert api.calls == ["A-2"]
                with pytest.raises(AionCapabilityResolutionError):
                    await original.run_async(args={}, tool_context=tc)
        finally:
            await toolset.close()


async def test_generic_error_is_not_replayed_or_evicted():
    async with gateway() as api:
        toolset = build(api)
        try:
            with turn("A-1") as context:
                tool, = await toolset.get_tools(readonly(context, "turn"))
                api.failure = -32602
                try:
                    result = await tool.run_async(args={}, tool_context=SimpleNamespace(runtime_context=context))
                except Exception as error:
                    assert "rejected" in repr(error)
                else:
                    assert "error" in result
            with turn("A-2") as context:
                await toolset.get_tools(readonly(context, "turn"))
            assert api.calls == api.resolutions == api.listings == ["A-1"]
        finally:
            await toolset.close()
