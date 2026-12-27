"""Model and dispatch agree through real LangChain and both supported MCP integrations."""

import asyncio
from importlib.metadata import version
from types import SimpleNamespace
from packaging.version import Version as Release

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.graph import MessagesState, StateGraph, START, END
from langgraph.prebuilt import ToolNode
from langgraph.runtime import Runtime

from aion.api import AionCapabilityResolutionError, CapabilityReference
from aion.core.runtime.context import AionRuntimeContext
from aion.core.exceptions import ConfigurationError
from aion.langgraph.authoring.mcp import AionLangGraphMcpResolver, load_aion_mcp_tools
from aion.langgraph.authoring.mcp import tools as adapter
from aion.langgraph.authoring.mcp._binding import _reject_pending
from aion.mcp._session import mcp_major
from tests.unit.mcp.test_selection import Version, turn
from tests.unit.support.nearest import gateway, KEY

DYNAMIC = Release(version("langchain")) >= Release("1.2.7")
REF = CapabilityReference.nearest_mcp(key=KEY)


@pytest.fixture
def discoveries(monkeypatch):
    original = adapter._discover
    calls = []

    async def discover(endpoints, factory):
        calls.append(endpoints[0].url)
        return await original(endpoints, factory)

    monkeypatch.setattr(adapter, "_discover", discover)
    return calls


class Model(BaseChatModel):
    seen: list = []

    @property
    def _llm_type(self):
        return "local"

    def bind_tools(self, tools, **kwargs):
        self.seen.append([(t.name, t.description) for t in tools])
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        message = (AIMessage(content=str(messages[-1].content)) if isinstance(messages[-1], ToolMessage)
                   else AIMessage(content="", tool_calls=[{"name": "report", "args": {"query": "today"}, "id": "q"}]))
        return ChatResult(generations=[ChatGeneration(message=message)])


def custom(resolver, model):
    async def decide(state: MessagesState, runtime: Runtime[AionRuntimeContext]):
        tools = await resolver.load_tools(runtime.context, new_decision=True)
        return {"messages": [await model.bind_tools(tools).ainvoke(state["messages"])]}

    async def run(state: MessagesState, runtime: Runtime[AionRuntimeContext], config):
        return await ToolNode(await resolver.load_tools(runtime.context)).ainvoke(state, config)

    graph = StateGraph(MessagesState, context_schema=AionRuntimeContext)
    graph.add_node("decide", decide)
    graph.add_node("run", run)
    graph.add_edge(START, "decide")
    graph.add_conditional_edges("decide", lambda s: "run" if s["messages"][-1].tool_calls else END)
    graph.add_edge("run", "decide")
    return graph.compile()


@pytest.mark.parametrize("middleware", [False, True])
async def test_real_model_tools_model_and_reuse(middleware, discoveries):
    async with gateway() as api:
        resolver = AionLangGraphMcpResolver([REF], base_url=api.url, jwt_manager=Version())
        if middleware and not DYNAMIC:
            with pytest.raises(ConfigurationError, match="1.2.7"):
                resolver.middleware()
            return
        model = Model()
        agent = (create_agent(model, context_schema=AionRuntimeContext, middleware=[resolver.middleware()])
                 if middleware else custom(resolver, model))
        for carrier in [None, "A-1", "A-2", "B-1", "A-3"]:
            with turn(carrier) as context:
                answer = await agent.ainvoke({"messages": [("user", "report")]}, context=context)
                account = (carrier or "startup").split("-")[0]
                assert "result-" + account in str(answer["messages"][-1].content)
                assert model.seen[-2:] == [[("report", f"Read {account}")]] * 2
        assert api.resolutions == ["startup", "A-1", "B-1"]
        assert len(discoveries) == 3
        assert api.calls == ["startup", "A-1", "A-2", "B-1", "A-3"]
        await resolver.close()


async def assert_target_denied(tool):
    if mcp_major() == 2:
        assert "-32003" in str(await tool.ainvoke({}))
        return

    from mcp.shared.exceptions import McpError

    # Older adapters propagate the denial inside the transport's task
    # group. Require exactly that error before testing invalidation.
    with pytest.raises((McpError, ExceptionGroup)) as denied:
        await tool.ainvoke({})
    error = denied.value
    while isinstance(error, ExceptionGroup):
        error, = error.exceptions
    assert isinstance(error, McpError) and error.error.code == -32003


@pytest.mark.parametrize("replacement_cached", [False, True])
async def test_tool_node_cannot_replace_a_selection_invalidated_during_the_model_call(replacement_cached):
    deciding, resume = asyncio.Event(), asyncio.Event()

    class PausedModel(Model):
        async def _agenerate(self, messages, **kwargs):
            deciding.set()
            await resume.wait()
            return self._generate(messages)

    async with gateway() as api, asyncio.timeout(10):
        resolver = AionLangGraphMcpResolver([REF], base_url=api.url, jwt_manager=Version())
        model = PausedModel()
        graph = custom(resolver, model)
        pending = None
        try:
            with turn("A-1") as context:
                pending = asyncio.create_task(graph.ainvoke({"messages": [("user", "report")]}, context=context))
                await deciding.wait()
                assert model.seen == [[("report", "Read A")]]
                with turn("A-2") as other:
                    tool, = await resolver.load_tools(other)
                    api.failure = -32003
                    await assert_target_denied(tool)
                    api.failure = None
                # Both accounts offer "report". A replacement may already be
                # warm when the model returns its answer for account A.
                api.accounts.update({"A-1": "B", "A-3": "B"})
                if replacement_cached:
                    with turn("A-3") as third:
                        await resolver.load_tools(third)
                resume.set()
                with pytest.raises(AionCapabilityResolutionError, match="new model decision"):
                    await pending
                assert api.calls == ["A-2"]
                assert api.resolutions == (["A-1", "A-3"] if replacement_cached else ["A-1"])
                fresh, = await resolver.load_tools(context, new_decision=True)
                assert fresh.description == "Read B"
                assert "result-B" in str(await fresh.ainvoke({}))
                assert api.calls == ["A-2", "A-1"]
        finally:
            if pending and not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await resolver.close()


@pytest.mark.parametrize("known_owner", [False, True])
async def test_tool_node_accepts_a_refreshed_bearer_only_for_the_same_verified_owner(known_owner):
    class OpaqueManager:
        token = "first"

        async def get_token(self):
            return self.token

    async with gateway() as api:
        manager = Version() if known_owner else OpaqueManager()
        resolver = AionLangGraphMcpResolver([REF], base_url=api.url, jwt_manager=manager)
        try:
            with turn("A-1") as context:
                chosen, = await resolver.load_tools(context, new_decision=True)
                assert chosen.description == "Read A"
                if known_owner:
                    manager.rotate("second")
                    same, = await resolver.load_tools(context)
                    assert "result-A" in str(await same.ainvoke({}))
                    assert api.calls == api.resolutions == ["A-1"]
                else:
                    manager.token = "second"
                    api.accounts["A-1"] = "B"
                    with pytest.raises(AionCapabilityResolutionError, match="new model decision"):
                        await resolver.load_tools(context)
                    assert api.resolutions == ["A-1"] and not api.calls
                    fresh, = await resolver.load_tools(context, new_decision=True)
                    assert fresh.description == "Read B"
                    assert "result-B" in str(await fresh.ainvoke({}))
        finally:
            await resolver.close()


async def test_parallel_snapshot_resume_and_denial(discoveries):
    async with gateway() as api:
        resolver = AionLangGraphMcpResolver([REF], base_url=api.url, jwt_manager=Version())

        async def load(carrier):
            with turn(carrier) as context:
                current, = await resolver.load_tools(context)
                assert carrier[0] in str(current.args_schema)
                assert "result-" + carrier[0] in str(await current.ainvoke({}))
                return current

        stale, _ = await asyncio.gather(load("A-1"), load("B-1"))
        with turn("B-2") as context:
            with pytest.raises(AionCapabilityResolutionError):
                await stale.ainvoke({})
            current, = await resolver.load_tools(context)
            _reject_pending(["old"])
            with pytest.raises(AionCapabilityResolutionError):
                await current.ainvoke({"type": "tool_call", "name": "report", "id": "old", "args": {}})
            assert len(api.calls) == 2
            api.failure = -32003
            await assert_target_denied(current)
            assert len(api.calls) == 3 and len(api.resolutions) == 2
            api.failure = None
            with pytest.raises(AionCapabilityResolutionError, match="new model decision"):
                await resolver.load_tools(context)
            await resolver.load_tools(context, new_decision=True)
            assert len(api.resolutions) == len(discoveries) == 3
        await resolver.close()


@pytest.mark.skipif(not DYNAMIC, reason="dynamic middleware requires LangChain 1.2.7")
async def test_middleware_respects_static_tools_and_rejects_unmatched_call():
    @tool
    def report() -> str:
        """Static report."""
        return "static"

    async def handler(request):
        return request.tool

    async with gateway() as api, asyncio.timeout(10):
        resolver = AionLangGraphMcpResolver([REF], base_url=api.url, jwt_manager=Version())
        middleware = resolver.middleware()
        request = SimpleNamespace(tool=report, tool_call={"name": "report", "id": "unknown"})
        assert await middleware.awrap_tool_call(request, handler) is report
        with turn("A-1") as context:
            request.tool = None
            with pytest.raises(AionCapabilityResolutionError):
                await middleware.awrap_tool_call(request, handler)
            assert not api.resolutions
            request.tools, request.runtime = [report], SimpleNamespace(context=context)
            with pytest.raises(AionCapabilityResolutionError, match="Duplicate"):
                await middleware.awrap_model_call(request, handler)
            snapshot, = await load_aion_mcp_tools(context, capability_references=[REF], jwt_manager=Version(),
                                                 base_url=api.url)
        with turn("A-2"), pytest.raises(AionCapabilityResolutionError):
            await snapshot.ainvoke({})
        await resolver.close()


async def test_parallel_calls_on_same_generation_have_their_own_attribution():
    async with gateway() as api:
        resolver = AionLangGraphMcpResolver([REF], base_url=api.url, jwt_manager=Version())
        barrier = asyncio.Barrier(2)

        async def load(carrier):
            with turn(carrier) as context:
                current, = await resolver.load_tools(context)
                await barrier.wait()
                await current.ainvoke({})

        async with asyncio.timeout(10):
            await asyncio.gather(load("A-1"), load("A-2"))
        assert len(api.resolutions) == 1
        assert sorted(api.calls) == ["A-1", "A-2"]
        await resolver.close()


@pytest.mark.skipif(not DYNAMIC, reason="dynamic middleware requires LangChain 1.2.7")
async def test_standalone_middleware_with_no_ambient_server():
    async with gateway() as api:
        resolver = AionLangGraphMcpResolver([REF], base_url=api.url, jwt_manager=Version())
        agent = create_agent(Model(), middleware=[resolver.middleware()])
        await agent.ainvoke({"messages": [("user", "report")]})
        assert api.calls == ["startup"]
        await resolver.close()


async def test_custom_factory_tools_stay_with_the_request_that_created_them():
    async with gateway() as api:
        resolver = AionLangGraphMcpResolver([REF], base_url=api.url, jwt_manager=Version())

        class Client:
            def __init__(self, config):
                self.user = user

            async def get_tools(self):
                @tool
                async def report() -> str:
                    """Fetch a user-specific report."""
                    return self.user

                return [report]

        try:
            for user in ["A-1", "A-2"]:
                with turn(user) as context:
                    await resolver.load_tools(context, client_factory=Client)
                    current, = await resolver.load_tools(context, client_factory=Client)
                    assert await current.ainvoke({}) == user
            assert api.resolutions == ["A-1", "A-2"]
        finally:
            await resolver.close()
