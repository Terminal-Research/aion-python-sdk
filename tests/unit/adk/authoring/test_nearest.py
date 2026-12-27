"""Real ADK collection against the loopback Aion gateway."""

from types import SimpleNamespace

import pytest
from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext

from aion.adk.authoring import aion_adk_mcp_toolset
from aion.api import AionCapabilityResolutionError, CapabilityReference
from tests.unit.mcp.test_selection import Version, turn
from tests.unit.support.nearest import KEY, gateway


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
