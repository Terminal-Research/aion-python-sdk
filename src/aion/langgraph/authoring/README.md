# aion.langgraph.authoring

LangGraph authoring toolkit for Aion. Provides state helpers, streaming utilities, and event-routing primitives that graph authors import directly. It never reaches into server or plugin machinery — that is a checked layering contract, not a convention.

---

## Installation

```bash
pip install "aionto-sdk[langgraph-authoring]"
```

Or, if you are serving the agent with Aion:

```bash
pip install "aionto-sdk[langgraph-server]"
```

The server extra already includes this one — install `[langgraph-authoring]` on its own only when something else runs the graph.

---

## Models

Audio content blocks keep their recording bytes. File preparation trims whitespace and maps MIME aliases to the
wire format, including MP3 and WAV.

Use `aion_chat_model` when you want LangGraph/LangChain model calls to flow
through Aion's OpenAI-compatible model proxy:

```python
from aion.langgraph.authoring import aion_chat_model

llm = aion_chat_model("model-id-from-control-plane")
```

The helper builds a `ChatOpenAI`, as `aion_chat_openai` does, with
`base_url="<AION_API_HOST>/v1"` and an Aion JWT provider backed by the
configured `AION_CLIENT_ID` and `AION_CLIENT_SECRET`. With
`configurable_fields` or `config_prefix` it calls LangChain's
`init_chat_model` with `model_provider="openai"` and the same connection
settings instead. Any other keyword arguments are passed through to LangChain.
Look up available model IDs in the Aion control plane model catalog.

The Aion chat wrapper streams the model request and assembles one answer for `invoke` or `ainvoke`.
The configurable LangChain model supports whole responses and streams.
Both factories propagate Aion credential, attribution, and missing-daemon errors on the first attempt.
Set `max_retries` to retry transient Model Service failures.

A call without `await` - `invoke` or `stream` - belongs in a synchronous
node, which LangGraph runs in a worker thread: the files of its request are
read through the turn's event loop, as for `ainvoke`. Inside an `async def`
node such a call runs on the turn's event loop and holds every turn of the
server until the model answers. The first one in the process logs a
warning, and a message with a file to read fails the task at once, with a
reason that says to call `ainvoke` or `astream` instead: the loop cannot
read the file while it waits for the call. `inline_files_sync` behaves the
same way.

---

## MCP tools

Use `load_aion_mcp_tools` after an `AionRuntimeContext` is available to load
explicit MCP references and runtime-resolved capability MCP tools:

```python
from aion.api import (
    CapabilityReference,
    CapabilitySubjectSource,
    RuntimeCapabilityReference,
)
from aion.langgraph.authoring import load_aion_mcp_tools

tools = await load_aion_mcp_tools(
    context,
    capability_references=[
        CapabilityReference.global_mcp(),
    ],
    runtime_capability_references=[
        RuntimeCapabilityReference.mcp(key="mcp.twitter.distribution"),
        RuntimeCapabilityReference.primary_mcp(
            CapabilitySubjectSource.INCOMING_DISTRIBUTION
        ),
    ],
)
```

The helper connects with Aion Version bearer auth and callback attribution
from the current runtime context, through whichever LangChain MCP library the
environment can import. `langchain-mcp-adapters` (`MultiServerMCPClient`),
which the LangGraph extras install, works with `mcp` below 2. With `mcp` 2 it
cannot import, and the helper uses `langchain.mcp` (`MCPAdapter`) instead,
which comes with langchain 1.4 or later as `langchain[mcp]`; the tools keep the
names the MCP servers give them either way. When neither imports, the error
names each failure and what to install.
`aion_langgraph_mcp_client` and the server-config helpers produce a
`MultiServerMCPClient` and its configuration, so they need
`langchain-mcp-adapters` and `mcp` below 2.
Use `aion_langgraph_mcp_client` for a persistent session spanning turns.
Its `session()` keeps HTTP credentials and trace metadata local to each call.
With `auto_initialize=False`, call `await session.initialize()` before using tools.
Exiting the session releases the transport and any queued credentials.
A custom client factory owns the lifetime of any session it opens.
Use `capability_references` for the SDK-level subject + kind + key shape, such
as the subjectless global metatools MCP server. Use
`runtime_capability_references` when the subject must be resolved from the
runtime request, such as a concrete MCP key on the active environment or the
primary MCP server for the incoming distribution.
Use `AionLangGraphMcpResolver` when you want to reuse the same MCP resolution
settings across invocations.

### Slack distributions

The tested [Slack distribution example](../../../../examples/langgraph/slack_distribution.py) shows
three compatible authoring levels: ordinary LangGraph messages, an explicit
`A2AInbox`/`A2AOutbox` hybrid, and SDK-aware event handlers. It also maps the
normalized Messaging context and parent context to Slack history calls loaded
from the incoming distribution's primary MCP capability. No distribution ID,
Slack token, app provisioning logic, or direct Web API client belongs in agent
code.

Use `Thread.reply`, `Thread.post`, and the streaming helpers for outbound
messages. Use distribution-bound MCP tools for provider history.

---

## Event Routing

Use `create_event_router` to create a normal LangGraph node that routes inbound A2A events to
handler functions based on event kind. Add the returned router with `builder.add_node(...)` and
connect it with ordinary LangGraph edges.

```python
from langgraph.graph import END, START, StateGraph
from aion.langgraph.authoring import create_event_router

builder = StateGraph(State)
builder.add_node(
    "aion_events",
    create_event_router(
        on_message=handle_message,
        on_reaction=handle_reaction,
        on_command=handle_command,
    ),
)
builder.add_edge(START, "aion_events")
builder.add_edge("aion_events", END)
```

Handlers receive only the parameters they declare — any subset is valid:

```python
async def handle_message(thread: Thread, message: Message, state: State):
    await thread.reply(f"Got your message: {message.text}")

async def handle_reaction(context: AionRuntimeContext, event):
    ...
```

Available injectable parameters: `state`, `runtime`, `context`, `event`, `distribution`,
`behavior`, `environment`, `principal_identity`, `service_identity`, `inbox`, `thread`,
`message`. Any other declared parameter is forwarded to LangGraph for native injection
(e.g. `config`, `store`).

Because the event router is just a node, applications can route into it from their own
entry nodes:

```python
builder.add_node("request_router", request_router)
builder.add_node("daemon", daemon_node)
builder.add_node("aion_events", create_event_router(on_message=handle_message))

builder.add_edge(START, "request_router")
builder.add_conditional_edges(
    "request_router",
    route_request,
    {
        "events": "aion_events",
        "daemon": "daemon",
    },
)
builder.add_edge("aion_events", END)
builder.add_edge("daemon", END)
```

---

## State Helpers — `Thread` and `Message`

`Thread` and `Message` are high-level wrappers over the raw A2A inbox. They are injected
automatically when declared in a handler registered via `create_event_router`.

### Thread

Bound to the current invocation. Wraps reply/post/thinking primitives with LangGraph streaming.

```python
async def handle_message(thread: Thread):
    # Reply — saved in task history
    await thread.reply("Processing your request...")

    # One thought — added to the task's aion:thinking-delta artifact
    await thread.thinking("Looking up the account...")

    # Post to an explicit target context
    await thread.post("Update from agent", target=some_routing_payload)

    # Stream an async generator as the answer (aion:stream-delta)
    async def token_stream():
        async for chunk in llm.astream(prompt):
            yield chunk

    await thread.post(token_stream())
```

A model's stream, as `token_stream` above, reaches the client once: the model calls that start while the thread reads
the iterator stay off LangGraph's own stream of the graph's messages (see the [server README](../server/README.md)).

`reply` sends back to where the inbound event came from: a text, a card, a streamed
answer or an artifact carries that routing target, and the task keeps it with what it
routes. `post` routes only with an explicit `target`. Output that carries no target goes
where the distribution's reply mode says.

### Message

Normalized inbound message. Exposes sender identity, text content and attached files. Provides `reply` and `react` shortcuts.

```python
async def handle_message(message: Message):
    print(message.text)      # normalized text
    print(message.user.id)   # sender user ID

    for file in message.files:               # attached files, inline or stored
        content = await file.read()          # bytes, downloaded once and kept
        print(file.name, file.media_type, len(content))

    await message.reply("Got it!")
    await message.react("thumbsup")
```

---

## Streaming Helpers

Use these inside any graph node that receives a `StreamWriter`. They emit events directly to the client during execution.

> **Note:** `emit_*` helpers and custom event models emit typed events into the LangGraph `custom` stream. These events are understood and converted to A2A protocol events only when the graph is served by `aion serve` with the `[langgraph-server]` extra installed. When running standalone — for example via `langgraph dev` or in unit tests — the events appear as raw objects in the stream, which is useful for debugging but produces no A2A output.

```python
from langgraph.types import StreamWriter
from langchain_core.messages import AIMessage, AIMessageChunk
from aion.core.a2a import data_artifact, file_artifact, text_artifact, url_artifact
from aion.langgraph.authoring import aemit_message, emit_artifact, emit_message, emit_thinking

def my_node(state: dict, writer: StreamWriter):
    # One thought — added to the task's aion:thinking-delta artifact
    emit_thinking(writer, "Searching knowledge base...")

    # Text answer as the task's result: the task gets no aion:assistant-answer
    emit_artifact(writer, text_artifact("Found 3 matching documents."))

    # Structured data artifact
    emit_artifact(writer, data_artifact({"status": "success", "results": [...]}, name="analysis"))

    # File artifact by URL
    emit_artifact(writer, url_artifact("https://example.com/report.pdf", mime_type="application/pdf"))

    # File artifact by raw bytes
    emit_artifact(writer, file_artifact(pdf_bytes, mime_type="application/pdf", name="report.pdf"))

    # Message + metadata in one event
    emit_message(writer, AIMessage(content="Done"), metadata={"progress": 100})

    return state
```

### Streaming chunks

`AIMessageChunk` emitted via `emit_message` produces chunks of the `aion:stream-delta` artifact, as LangGraph's automatic `messages` stream mode does. A section ends with `last_chunk=true`: on its last chunk when langchain-core marks it (`chunk_position="last"`), or else on an empty chunk after it, sent when a full `AIMessage` follows the chunks or the run ends. The text is never sent again; when the task stops, the server joins it into one part. The task keeps the last section, and the streamed text never becomes a message:

```python
def streaming_node(state: dict, writer: StreamWriter):
    for piece in ["The deployment", " has reached", " 80%."]:
        emit_message(writer, AIMessageChunk(content=piece))
    return state
```

`emit_message` accepts a sync iterator such as `llm.stream(...)`. `aemit_message` accepts an async iterator such as `llm.astream(...)`. Each returns the completed message. Returning it in `messages` also records that reply in task history under its ID, with any edits the node made. The task keeps its streamed artifact.

```python
def answer_node(state: dict, writer: StreamWriter):
    return {"messages": [emit_message(writer, llm.stream(state["messages"]))]}


async def answer_node_async(state: dict, writer: StreamWriter):
    return {"messages": [await aemit_message(writer, llm.astream(state["messages"]))]}
```

LangGraph streams every model call a node makes on its own `messages` stream. The model calls that start while `emit_message` or `aemit_message` reads an iterator stay off that stream, so the answer goes out once, with the `routing` and `metadata` given, and a call whose result the iterator does not yield does not reach the client. Reading an iterator with `emit_message` blocks the thread that runs the node; in an async node, use `aemit_message`.

A node that reads a model's stream itself and emits each chunk - `for chunk in llm.stream(prompt): emit_message(writer, chunk)` - sends a copy of a call LangGraph streams already. The server sends the call from the `messages` stream and leaves the copy out, with the `routing` and `metadata` the node gave its chunks; the same holds for the message such a call returned. Pass the stream itself to keep them.

---

## Reading the conversation

`emit_*` write what a turn says; `aion.core.agent.conversation` reads what the
conversation already holds - its messages, its earlier tasks, their artifacts
and files - for the turn the server is running. A node calls it without
arguments: the server installs the turn's conversation before the graph runs.

```python
from a2a.types import Role

from aion.core.a2a import answer_text
from aion.core.agent import conversation

async def my_node(state: dict):
    recent = await conversation.list_messages(limit=10)
    last_question = await conversation.list_messages(role=Role.ROLE_USER, limit=1)

    reports = await conversation.list_artifacts(name="report.md", limit=1)
    if reports:
        draft = await reports[0].read_text()

    previous = await conversation.list_tasks(limit=2)
    if previous:
        said = answer_text(previous[-1])
```

Outside `aion serve` - a unit test, `langgraph dev` - no conversation is
installed and the calls raise `ConversationUnavailableError`:
`conversation.is_available()` asks first, and `aion.core.agent.testing` gives
a test an `InMemoryConversation` to read. See "Conversation history" in the
`aion.core` README for every read.

---

## Client Events Reference

| Trigger | Client receives |
|---|---|
| LLM output chunk (automatic via `messages` stream) | `TaskArtifactUpdateEvent(aion:stream-delta)`, `last_chunk=true` on the chunk langchain-core marks last |
| End of a streamed section whose last chunk was not marked | `TaskArtifactUpdateEvent(aion:stream-delta, append=true, last_chunk=true)` with one empty text part |
| `emit_message(AIMessage)` | `TaskStatusUpdateEvent(working, message=...)` |
| `emit_message(AIMessageChunk)` | `TaskArtifactUpdateEvent(aion:stream-delta)` |
| `emit_message(iterator)` / `await aemit_message(async_iterator)` | `TaskArtifactUpdateEvent(aion:stream-delta)`, one section, ended by the whole message |
| `emit_thinking(text)` / `thread.thinking(text)` | `TaskArtifactUpdateEvent(aion:thinking-delta)`, one part per thought |
| `emit_message(AIMessage, metadata=...)` | `TaskStatusUpdateEvent(working, message=..., metadata=...)` |
| `emit_artifact(url_artifact(...))` / `emit_artifact(data_artifact(...))` / `emit_artifact(text_artifact(...))` | `TaskArtifactUpdateEvent` |
| `thread.reply` / `thread.post` with text or a message | `TaskStatusUpdateEvent(working, message=...)` |
| `thread.reply` / `thread.post` with an `Artifact` | `TaskArtifactUpdateEvent` |

For the complete mapping reference, see [Message Mapping](https://docs.aion.to/sdk/python/frameworks/langgraph/message-mapping).

### Select MCP tools for each execution

Construct an `AionLangGraphMcpResolver` once with
`capability_references=[CapabilityReference.nearest_mcp(key="mcp.analytics")]`.
In a custom graph under `aion serve`, bind the tools from
`await resolver.load_tools(runtime.context, new_decision=True)` before each
model decision. Pass `await resolver.load_tools(runtime.context)` to
`ToolNode`. If another turn invalidates the selection, the second load
raises `AionCapabilityResolutionError`. The same check applies if a runtime
reference changes or the SDK cannot verify that a refreshed bearer belongs
to the same owner. Ask the model again with fresh tools before dispatching.
A tool with the same name may reach a different account.

Outside a server invocation or for parallel decisions within one turn,
keep each decision's list in the node that both binds and runs those tools.
With async `create_agent` on LangChain 1.2.7 or later, supply
`middleware=[resolver.middleware()]` instead. Static tool names must be distinct.

Use the same custom `client_factory` object in both nodes when supplying one.
Its tools can depend on the current user, so only this invocation can reuse them.

Tools returned by `load_aion_mcp_tools` are snapshots. Don't carry a nearest
snapshot into a different turn. If a pending call has lost its original
selection, ask the model again. Call `await resolver.close()` at shutdown.
