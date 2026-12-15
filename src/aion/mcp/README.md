# aion.mcp

Utilities for Aion MCP integrations.

The subpackage can:

- proxy a local MCP server configured in `aion.yaml`
- build authenticated remote MCP endpoint configs for Aion servers

The endpoint helpers are part of the base `pip install aionto-sdk`. The local
proxy is the exception: the ASGI proxy libraries it runs on arrive with an
agent server extra, and it is imported only when `load_proxy` is called. In a
base install the call raises `MissingOptionalDependency` naming the install
commands; importing `aion.mcp` still works.

## Remote endpoints

The remote endpoint helpers use the configured `AION_CLIENT_ID` and
`AION_CLIENT_SECRET` through the SDK JWT manager. Each returned endpoint
contains the Version bearer and request-local callback attribution and can be
passed to LangChain's MCP adapter. Build endpoints inside the current invocation;
do not cache another caller's headers. Explicit selector overrides are rejected.

Direct endpoint headers include the current W3C trace context when available.
The LangGraph and ADK adapters keep the endpoint's credentials in their
connection settings and resolve the trace on each HTTP request. This keeps
startup spans out of subsequent tool calls and per-turn trace IDs out of
ADK's toolset cache. The gateway gives valid MCP `params._meta.traceparent`
precedence over the HTTP header.

```python
from langchain_mcp_adapters.client import MultiServerMCPClient
from aion.api import CapabilityReference, CapabilitySubject
from aion.mcp import aion_mcp_endpoint

metatools = await aion_mcp_endpoint(
    CapabilityReference.global_mcp(),
)
twitter = await aion_mcp_endpoint(
    CapabilityReference.mcp(
        CapabilitySubject.environment("env-id"),
        key="mcp.twitter.distribution",
    ),
)
primary_distribution = await aion_mcp_endpoint(
    CapabilityReference.primary_mcp(
        CapabilitySubject.distribution("distribution-id")
    ),
)

client = MultiServerMCPClient(
    metatools.as_multi_server_config()
    | twitter.as_multi_server_config()
    | primary_distribution.as_multi_server_config()
)
tools = await client.get_tools()
```

Use `aion_mcp_endpoint_sync` from synchronous setup code.

The metatools endpoint exposes stable tools such as `aion_tool_search`
and `aion_tool_execute`. Capability endpoints address concrete MCP servers
exposed by distribution, environment, or agent subjects. New code can use
`aion_mcp_endpoint` with a `CapabilityReference` when it wants SDK-level
addressing by subject, kind, and primary-or-concrete key selector. For runtime
code, `aion_runtime_context_mcp_endpoints` takes opaque callback attribution from
`AionRuntimeContext`; pass `CapabilityReference.global_mcp()` in
`capability_references` when the global metatools MCP server should be
connected.

## Local proxy

`load_proxy` reads `aion.yaml` using PyYAML and returns an ASGI proxy when
`aion.mcp.port` is configured. It imports its ASGI dependencies at the moment
it is called, so importing `aion.mcp` in a base install stays cheap and never
asks for a server extra.

Calling it there is what needs one. Without an agent server extra the call
raises `aion.core.utils.optional_deps.MissingOptionalDependency`:

```
aion.mcp.load_proxy requires optional dependencies.
Install one of the agent server extras:
  pip install "aionto-sdk[langgraph-server]"  # LangGraph agents
  pip install "aionto-sdk[adk-server]"        # Google ADK agents
```
