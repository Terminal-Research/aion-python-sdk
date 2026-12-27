# aion.mcp

Utilities for Aion MCP integrations: authenticated remote MCP endpoint configs
for Aion servers. They are part of the base `pip install aionto-sdk`.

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

MCP 2 carries the sender's context into its HTTP transport. Its idle streams
keep the last copy. For a pooled ADK session the SDK gives each request a
separate reference to its caller and clears that reference on return or
cancellation. The HTTP header and tool metadata keep the caller's trace
parent even if the worker starts a new trace. A cancellation notice that
arrives after its caller exits uses only Version credentials. Nearest tool
calls still require a valid selection.

With MCP 1, if the client library cannot associate the writer with its
session, the SDK logs a warning and opens a fresh session for each operation.
Stateful operations such as subscriptions need a compatible persistent
transport.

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

An endpoint's `transport` is `"http"`, streamable HTTP. `as_langchain_config()`
and `as_multi_server_config()` write it the way the installed
`langchain-mcp-adapters` takes it: `"http"` from 0.2.0 on, and
`"streamable_http"` for 0.1.11 to 0.1.14, which refuse any other name for
streamable HTTP. The release is read from the installed package's metadata,
so the config is built without importing the adapter.

The metatools endpoint exposes stable tools such as `aion_tool_search`
and `aion_tool_execute`. Capability endpoints address concrete MCP servers
exposed by distribution, environment, or agent subjects. New code can use
`aion_mcp_endpoint` with a `CapabilityReference` when it wants SDK-level
addressing by subject, kind, and primary-or-concrete key selector. For runtime
code, `aion_runtime_context_mcp_endpoints` takes opaque callback attribution from
`AionRuntimeContext`; pass `CapabilityReference.global_mcp()` in
`capability_references` when the global metatools MCP server should be
connected.

### Portable addresses

Pass `CapabilityReference.nearest_mcp(key="mcp.example")` to the authenticated
helpers. They resolve distinct keys in order, up to 50 per request, before
connecting. A tie or an unavailable key raises `AionCapabilityResolutionError`
and stops the entire load. Choose an explicit subject to disambiguate.
Subjectless `mcp(key=...)` and `global_mcp()` still go directly to the control plane.

The reusable adapters select both routes and complete tool definitions.
Reuse lasts at most 60 seconds from discovery, sometimes less. A new
execution or receiving environment gets its own selection. An unknown
owner or unverified attribution prevents sharing across invocations.
The original credentials and trace are obtained anew for every call.
A rejected destination or changed inventory invalidates its tools. Load
again for a new model decision. The SDK never retries on another account.
For a stream that has already returned HTTP 200, the API identifies a rejected
target with `mcp_target_denied` or `mcp_target_not_found` in `error.data.code`.
An unmarked invalid argument error leaves the selection intact.
