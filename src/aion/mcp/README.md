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

The SDK uses the configured Version credentials. An endpoint's `headers`
are a snapshot for direct use in the current invocation. A client that copies
those headers into its own transport must rebuild them for each invocation.
The optional `usage_attribution` argument populates that snapshot. Send an
explicit carrier on an individual request if the runtime cannot supply it.
A carrier in fixed HTTP defaults must match the current invocation.

For fixed capabilities, SDK-managed clients and tools can be constructed at
startup. They consult the token manager for a usable bearer and resolve the
current turn's usage carrier and W3C trace on each request. A direct token
passed to `aion_mcp_authorization_headers` is static. An explicit context
supplied outside a server provides a fallback for that invocation. Resolve
runtime references again whenever the target environment or distribution
can change.

For a persistent MCP 1 session, use `aion_langgraph_mcp_client().session(...)`
or the ADK toolset helpers. MCP 1 sends POSTs from the task that opened the
session. The SDK pairs each outgoing JSON-RPC request with its HTTP headers
within that session. Notifications and explicit stream resumptions use the
sender's context. Background streams, replies with no associated invocation
and session shutdown use Version credentials alone. A valid trace parent in
`params._meta` takes precedence over an explicit HTTP parent, followed by
the active span and the A2A traceability extension. Both carriers use the
selected parent's trace state. The SDK omits OpenTelemetry baggage.
A third-party client built from a config alone should open a session
per invocation, as LangChain's `get_tools()` tools do.

MCP 2 carries the sender's context into its HTTP transport. With MCP 1, if
the client library cannot associate the writer with its session, the SDK
logs a warning and opens a fresh session for each operation. Stateful
operations such as subscriptions need a compatible persistent transport.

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
