"""Per-decision LangChain tool adapters. Nothing here becomes graph state."""

from __future__ import annotations

from copy import copy, deepcopy
from functools import wraps
from importlib.metadata import version
from weakref import finalize

from aion.core.exceptions import AionCapabilityResolutionError, ConfigurationError
from aion.core.runtime.context._execution import _current
from aion.mcp._selection import _STALE


def _reject_pending(ids):
    """Remember only IDs already pending at server resume, never the old arguments."""
    invocation = _current.get()
    if invocation:
        invocation.local[_reject_pending] = frozenset(ids)


def _tool(tool, binding):
    """Keep a StructuredTool's schema and callback signature, binding only its implementation."""
    bound = copy(tool)
    if isinstance(getattr(tool, "args_schema", None), dict):
        bound.args_schema = deepcopy(tool.args_schema)
    coroutine = getattr(tool, "coroutine", None)
    if coroutine is not None:
        @wraps(coroutine)
        async def call(*args, **kwargs):
            async with binding.calling():
                return await coroutine(*args, **kwargs)

        bound.coroutine = call
        bound.func = None
    invoke = bound.ainvoke

    @wraps(invoke)
    async def ainvoke(input, *args, **kwargs):
        invocation = _current.get()
        if (invocation and isinstance(input, dict) and input.get("type") == "tool_call"
                and input.get("id") in invocation.local.get(_reject_pending, ())):
            raise AionCapabilityResolutionError(_STALE)
        if coroutine is None:
            async with binding.calling():
                return await invoke(input, *args, **kwargs)
        return await invoke(input, *args, **kwargs)

    object.__setattr__(bound, "ainvoke", ainvoke)
    return bound


def _name(tool):
    if isinstance(tool, dict):
        return tool.get("function", tool).get("name")
    return tool.name


def _unique(tools, static=()):
    names = {_name(tool) for tool in static}
    for tool in tools:
        name = _name(tool)
        if name in names:
            raise AionCapabilityResolutionError(f"Duplicate MCP tool name {name!r}. Choose distinct names.")
        names.add(name)
    return tools


def _middleware(resolver):
    from langchain.agents.middleware import AgentMiddleware

    # Earlier create_agent validates names against static tools before
    # dispatching and omits the tools node when only middleware supplies tools.
    from packaging.version import Version
    if Version(version("langchain")) < Version("1.2.7"):
        raise ConfigurationError(
            "Dynamic MCP middleware requires langchain>=1.2.7. Use resolver.load_tools in custom nodes."
        )

    # Outside the server, tie dispatch to the actual in-memory AI message.
    # A deserialized or replayed checkpoint cannot supply that evidence.
    standalone = {}
    slot = object()

    class _McpMiddleware(AgentMiddleware):
        async def awrap_model_call(self, request, handler):
            # Only the model hook may replace a rejected selection. The tool
            # hook consumes the exact implementation saved for each call ID.
            tools = _unique(await resolver.load_tools(request.runtime.context, new_decision=True), request.tools)
            dynamic = {tool.name: tool for tool in tools}
            response = await handler(request.override(tools=[*request.tools, *tools]))
            model = getattr(response, "model_response", response)
            for message in getattr(model, "result", [model]):
                calls = {call["id"]: dynamic[call["name"]] for call in getattr(message, "tool_calls", ())
                         if call.get("id") and call["name"] in dynamic}
                if not calls:
                    continue
                invocation = _current.get()
                if invocation:
                    pending = invocation.local.setdefault(slot, {})
                    if pending.keys() & calls.keys():
                        raise AionCapabilityResolutionError(_STALE)
                    pending.update(calls)
                else:
                    standalone[id(message)] = calls
                    finalize(message, standalone.pop, id(message), None)
            return response

        async def awrap_tool_call(self, request, handler):
            if request.tool is not None:
                return await handler(request)
            invocation = _current.get()
            call = request.tool_call
            if invocation:
                pending = invocation.local.get(slot, {})
            else:
                state = request.state
                messages = state.get("messages", ()) if isinstance(state, dict) else getattr(state, "messages", ())
                pending = next((standalone[id(m)] for m in reversed(messages) if id(m) in standalone), {})
            tool = pending.pop(call.get("id"), None)
            if tool is None or tool.name != call["name"]:
                raise AionCapabilityResolutionError(_STALE)
            return await handler(request.override(tool=tool))

    return _McpMiddleware()
