"""Synchronous ADK tools run in ADK's tool thread pool, off the server's event loop.

google-adk reads ``RunConfig.tool_thread_pool_config`` outside live streaming
from 2.11; the tests of a running turn need that version.
"""

from __future__ import annotations

import asyncio
import threading
from importlib.metadata import version
from unittest.mock import Mock

import pytest
from a2a.types import Message, Part, Role, TaskStatusUpdateEvent
from google.adk.agents import LlmAgent
from google.adk.agents.run_config import ToolThreadPoolConfig
from google.adk.memory import InMemoryMemoryService
from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.adk.sessions import InMemorySessionService
from google.genai import types

from aion.adk.authoring.invocation import emit_message, get_adk_emitter
from aion.adk.server.artifacts.backends.a2a import A2AArtifactService
from aion.adk.server.execution.adk_executor import ADKExecutor
from aion.adk.server.execution.runner import RUN_CONFIG, WHOLE_RUN_CONFIG
from aion.core.config.models import AgentConfig
from aion.core.runtime.context.models import AionRuntimeContext
from aion.core.runtime.context.registry import AionRuntimeContextRegistry
from aion.server.agent.adapters import ExecutionConfig, StateScope
from aion.server.agent.execution.context.providers import RequestScopeRuntimeContextProvider

WAIT = 5.0
"""Seconds a tool waits for the event loop before the test gives up on it."""

pool_runs_sync_tools = pytest.mark.skipif(
    tuple(int(part) for part in version("google-adk").split(".")[:2]) < (2, 11),
    reason="google-adk before 2.11 reads the tool thread pool setting only in live streaming",
)


class _CallsTheToolOnce(BaseLlm):
    """A model that calls ``lookup`` once, then answers."""

    model: str = "scripted"

    async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
        answered = any(
            part.function_response for content in llm_request.contents for part in content.parts or []
        )
        if answered:
            part = types.Part(text="done")
        else:
            part = types.Part(function_call=types.FunctionCall(name="lookup", args={"q": "x"}))
        yield LlmResponse(content=types.Content(role="model", parts=[part]), partial=False)


def _executor(tool, *, streaming: bool = True) -> ADKExecutor:
    return ADKExecutor(
        LlmAgent(name="looker", model=_CallsTheToolOnce(), tools=[tool]),
        AgentConfig(path="m:agent", capabilities={"streaming": streaming}),
        agent_id="agent-1",
        session_service=InMemorySessionService(),
        artifact_service=A2AArtifactService(),
        memory_service=InMemoryMemoryService(),
    )


async def _turn(executor: ADKExecutor):
    request = Mock(
        task_id="t-1",
        context_id="ctx-1",
        message=Message(message_id="m-1", role=Role.ROLE_USER, parts=[Part(text="look it up")]),
    )
    config = ExecutionConfig(
        task_id="t-1", context_id="ctx-1", state_scope=StateScope(agent_id="agent-1", owner_scope="owner")
    )
    AionRuntimeContextRegistry.set_provider(RequestScopeRuntimeContextProvider())
    AionRuntimeContextRegistry.set_current_context(AionRuntimeContext())
    try:
        async for event in executor.stream(request, config):
            yield event
    finally:
        AionRuntimeContextRegistry.set_current_context(None)
        AionRuntimeContextRegistry.clear_provider()


def _texts(event) -> list[str]:
    if isinstance(event, TaskStatusUpdateEvent) and event.status.HasField("message"):
        return [part.text for part in event.status.message.parts]
    return []


@pytest.mark.parametrize("config", [RUN_CONFIG, WHOLE_RUN_CONFIG], ids=["streaming", "whole"])
def test_every_run_gives_synchronous_tools_adks_thread_pool(config) -> None:
    assert config.tool_thread_pool_config == ToolThreadPoolConfig()


@pool_runs_sync_tools
@pytest.mark.parametrize("streaming", [True, False])
async def test_a_synchronous_tool_runs_while_the_event_loop_goes_on(streaming: bool) -> None:
    """The tool waits for a coroutine on the loop: on the loop's own thread it would wait in vain."""
    loop_ran = threading.Event()
    seen: dict[str, object] = {}

    def lookup(q: str) -> str:
        """Look something up."""
        seen["thread"] = threading.current_thread()
        seen["loop_ran"] = loop_ran.wait(WAIT)
        return "found"

    async def on_the_loop() -> None:
        while "thread" not in seen:
            await asyncio.sleep(0.01)
        loop_ran.set()

    other = asyncio.create_task(on_the_loop())
    events = [event async for event in _turn(_executor(lookup, streaming=streaming))]
    await other

    assert seen["thread"] is not threading.main_thread()
    assert seen["loop_ran"] is True
    assert ["done"] in [_texts(event) for event in events]


@pool_runs_sync_tools
async def test_a_message_a_synchronous_tool_sends_reaches_the_stream_while_the_tool_runs() -> None:
    delivered = threading.Event()
    seen: dict[str, bool] = {}

    def lookup(q: str) -> str:
        """Look something up."""
        emit_message(get_adk_emitter(), "Looking it up...")
        seen["delivered"] = delivered.wait(WAIT)
        return "found"

    texts = []
    async for event in _turn(_executor(lookup)):
        if _texts(event) == ["Looking it up..."]:
            delivered.set()
        texts.append(_texts(event))

    assert seen["delivered"] is True
    assert texts.index(["Looking it up..."]) < texts.index(["done"])
