# Executors and executable extensions

The server runs every task with an executor from one pool, `TaskExecutorPool`,
and calls each the same way, through `TaskExecutor`: `stream` for a new task,
`resume` for a message that continues one, `cancel` to stop its running turn,
and `aclose` once, at the end of a server shutdown, to release what it holds.
An executor yields A2A events, which go the standard way
(`AionEventPipeline`); the turn around them is the server's. The pool holds
two kinds of executor:

- the agent's **framework executor** (`AgentFrameworkExecutor`), which the
  framework's plugin (LangGraph, ADK) creates from the agent's code. It
  serves every task no executable extension takes, and also owns the
  framework's state of a context, which `DeleteContext` removes;
- the executor of each **executable extension** the agent enables
  (`ExtensionExecutor`): an A2A extension whose own executor runs the task in
  place of the agent's framework. A request that activates it starts a task
  of its executor, and every later message and cancel of that task goes to
  the same executor.

The one executable extension the server ships is behavior evolution
(`BEHAVIOR_EVOLUTION_EXTENSION_URI_V1`): a thin wrapper in the SDK around the
evolution toolkit, a package of its own (`aion-toolkit-behavior-evolution`).
Nothing registers itself: the server ships the list of its executable
extensions.

| Where | What |
| --- | --- |
| `src/aion/server/agent/adapters/interfaces/executor.py` | `TaskExecutor`, `AgentFrameworkExecutor`, and what one execution is told (`ExecutionConfig`, `StateScope`). |
| `src/aion/server/agent/execution/pool.py` | `TaskExecutorPool`, the route of a new task kept on the call context (`EXTENSION_ROUTE_STATE_KEY`), and the JSON-RPC refusals `extension_unavailable`, `task_busy` and `context_busy`. |
| `src/aion/server/agent/execution/request_executor.py` | `AionAgentRequestExecutor`: one path for every executor - the turn, its outcome, cancel, shutdown. |
| `src/aion/server/agent/execution/extensions/executable.py` | `ExtensionExecutor`, `ExecutableExtensionDescriptor`, `parse_options`. |
| `src/aion/server/agent/execution/extensions/registration.py` | `EXECUTABLE_EXTENSIONS`, `register_extensions` and `create_extension_executors`, the two steps of `AppFactory`. |
| `src/aion/server/agent/execution/extensions/model_service.py`, `secret_values.py` | Access to the Aion model service on a caller's behalf, and the deployment's secret values. |
| `src/aion/core/agent/conversation.py`, `src/aion/core/runtime/context/conversation.py` | The conversation of a turn, which every executor reads: its messages, its tasks, its artifacts and their files, its generation, and the number a task writes an artifact under. |
| `src/aion/core/a2a/content.py` | Reading a message, an artifact or a task: its text, data and file parts, the messages a task adds to its conversation, the text a task answered with. |
| `src/aion/core/agent/testing.py` | `InMemoryConversation` and `use_conversation`: a conversation for the tests of code that reads one, without a server. |
| `src/aion/server/tasks/conversation.py` | `StoredConversations`: the conversation of each turn over the server's stores, installed on the turn's runtime context. |
| `src/aion/server/agent/execution/extensions/evolution.py` | `EvolutionExecutor`, its options (`EvolutionOptions`) and its descriptor. |
| `src/aion/core/a2a/codes.py`, `src/aion/core/a2a/errors.py` | The codes the server reserves and the A2A shape of an extension's error; in core, so an executor that needs only the SDK base uses them. |
| `src/aion/server/tasks/context_artifacts.py`, `context_runs.py` | The readers of an artifact's versions, and of who holds a context, when it was created and its tasks, over the in-memory store or PostgreSQL. |
| `tests/support/scripted_executor/`, `tests/support/executors.py` | The executors the SDK's own tests drive the server with, and a stand-in for the evolution toolkit; see [Testing](#testing). |

## Registration and creation

`AppFactory._initialize` takes two steps:

1. `register_extensions(agent_config)`, before the agent card exists: the
   registry is filled afresh with the protocol extensions of `aion.core`
   (`register_protocol_extensions`) and the executable extensions of
   `EXECUTABLE_EXTENSIONS`, and activates every URI `enabled_extensions`
   lists. It returns the enabled executable extensions with their options.
2. `create_extension_executors(enabled)`, once the agent is built: each
   enabled executable extension's executor is created with its options. The
   pool is the agent's framework executor plus these, and the request
   executor is built over it, with the conversation of each turn over the stores
   (`StoredConversations`).

An executor that cannot be created - options it refuses, a package, a
variable or a program it needs missing on this deployment - raises
`ConfigurationError` naming the extension and why, and the server does not
start. An extension the agent does not enable is registered and nothing
more: its executor is not created.

### Options in `aion.yaml`

An `enabled_extensions` entry is a URI, or a URI mapped to the options of an
executable extension:

```yaml
enabled_extensions:
  - "https://docs.aion.to/a2a/extensions/aion/behavior/evolution/1.0.0":
      callers: [platform, anonymous_session]
```

An empty block (`{}` or nothing) keeps the defaults, like a bare URI. The
executor validates its options itself, usually with `parse_options(model,
uri, options)`: an option it does not take or a value it does not allow is a
configuration error naming the URI and the fields. Options given to a URI
that is not an executable extension of this server (any protocol extension)
are one too, and so is a URI listed twice. The options are the agent's own:
the card's `AgentExtension.params` stays empty.

An option is what the agent is - the same wherever it runs, reviewed with
its code. What differs from one deployment to another - where a call goes,
its credentials, paths - is the deployment's environment, which the executor
reads itself.

## An extension's executor

`ExtensionExecutor(options)` is created once and serves every task of its
extension, concurrently. `stream(context, config)` and
`resume(context, config)` get the a2a `RequestContext` - the message, the
call context with the caller (`verified_caller`), the task - and the
`ExecutionConfig` of the turn; the request's runtime context, with its
extensions, callback attribution and the turn's conversation,
is current while the turn runs (`AionRuntimeContextRegistry`).
`cancel(config, within=)` stops the turn; see [Cancel](#cancel) and
[Stopping](#stopping).

Everything particular to the extension is the executor's own:

- **its payload** - read from the message with a `MessagesCollector` over its
  payload models;
- **who may call it, what it may run** - checked when the turn starts;
- **one task per context**, if it needs it -
  `conversation.list_tasks(states=UNFINISHED_TASK_STATES)` (the set is in
  `aion.core.a2a`) lists the context's tasks without an outcome, oldest first, whoever owns
  them, and the executor picks its own by their route
  (`routed_extension_of`); the read holds across the servers of the agent,
  and nothing locks the context between it and the task's first write;
- **artifact versions** - see [Artifact versions](#artifact-versions);
- **a message into its running task** - `message_to_busy_task`, `"refuse"`
  for an extension: the server refuses it with `task_busy` before the
  task changes. An executor that sets `"queue"` gets the message as the
  task's next turn (`resume`), as a2a-sdk serves it: after the running turn
  on the server running it, alongside it on another server, where the task's
  version decides which writes land. The message never reaches the running
  turn.

An executor refuses its request by raising
`ExtensionRejection(code, message, retryable=...)` before it yields
anything; the server closes the task `REJECTED` with the refusal in the
extension's error shape.

### Events

The executor yields `TaskStatusUpdateEvent` and `TaskArtifactUpdateEvent`
and writes them whole; the server does not translate them:

- the Event extension's markup of its messages (`type`, `source`, `id`);
- its state for clients, when it keeps one, as an artifact of its own: one
  data part with the Event extension's schema markup (`{uri}#Name`), written
  whole (`append` false) on every update that changes it, so the task holds
  the last one written and the context one version of it per task, like the
  extension's other artifacts (evolution's `evolution-run`). Its input comes
  the same way, as a schema-tagged data part of the request message, so the
  extension's contract is one schema in and one out, as in every Aion
  extension. A later turn reads the state from `context.current_task`;
- the masking of secret values in everything it reports, and any limits of
  its own;
- a thought of the run as `thinking_delta(...)` (`aion.core.a2a.deltas`),
  one more text part of the task's `aion:thinking-delta` artifact;
- an error as `error_parts(uri, code, text, retryable)`
  (`aion.core.a2a.errors`): a text part for a person and a data part
  `{code, message, retryable}` with schema `{uri}#ExtensionError` for a
  program.

The request executor asks the executor for its next event once it has put
the previous one on the run's queue; a2a-sdk stores it afterwards, on its
own schedule. So an executor that waits for the server to take an event knows
the event is queued, not stored: a server that stops in between loses it. An
executor that announces an external action (a push) before taking it keeps
the action's outcome recoverable outside the task (the pushed branch), not
only in the announcement.

### Numbers

A payload and the executor's state travel as protobuf `Struct` values - a
data part of a message or of an artifact - and a `Struct` holds every number
as a double: an integer a client sends in a directive, or one the executor
wrote into its state, arrives as `3.0`. A payload model declares an integer
field as `int`, which pydantic (in its default, non-strict mode) fills from
`3.0` and refuses for `1.5`, and a fractional one as `float`. Numbers are
never sent as strings.

### The conversation of a turn

The request executor installs the conversation of every turn it runs on the
turn's runtime context (`AionRuntimeContext.conversation`), for the
framework executor and an extension's alike: `StoredConversations.for_turn`
over the task store, `ContextRuns` and `ContextArtifacts`. An executor - or
an agent's own code - reads it with `aion.core.agent.conversation`, whose
functions take the current turn's conversation; outside a turn they raise
`ConversationUnavailableError`, and `conversation.is_available()` asks
first. `conversation.current()` returns the conversation object itself.
Code an executor calls within its turn reads the same conversation with the
same functions, so an executor hands no lookup on: the
evolution toolkit finds the context's `evolution-spec` artifact with
`conversation.get_artifact` itself.

Every read is of the turn's context, for the holder the caller was admitted
as (`holder_of`): a private context's tasks are its user's, a shared
context's are all its participants'. Each read first checks that this holder
still holds the context (`ContextRuns.holds`), so a context being deleted,
or one another holder presents under the same id, reads as empty. This is
the holder, not the task owner. Every read is a query, not a cache, so any
server of the agent answers from what the store holds.

Tasks and messages come oldest first, artifacts newest first, and a `limit`
always counts from the newest end. The names follow the A2A methods
(`ListTasks`, `GetTask`): `list_*` answers with a list, narrowed by its
arguments, and `get_*` with one object, or None without it.

| Read | Answer |
| --- | --- |
| `list_messages(role=, task_id=, limit=, offset=)` | The conversation messages of the context's tasks, of one `a2a.types.Role` with `role` - history plus a running task's current message, without the events an agent keeps for itself (`is_conversation_message`). `offset` skips the newest ones, to page backwards. |
| `get_task(task_id)`, `get_current_task()` | A task of the context as the store holds it, with its history and artifacts - one by its id, or the turn's own; None for any other task. |
| `list_tasks(states=, limit=)` | The context's tasks: in the given `TaskState` values, the newest `limit` of them. `aion.core.a2a` names the groups of states - `TERMINAL_TASK_STATES`, `INTERRUPT_TASK_STATES`, `ACTIVE_TASK_STATES` and `UNFINISHED_TASK_STATES`, a task without an outcome. |
| `list_artifacts(name=, task_id=, all_versions=, include_sdk=, limit=)` | The latest version of every artifact of the context, as `ArtifactVersion`: with one name, of one task, the newest `limit` of them; the artifacts the SDK fills itself for every task (`ArtifactId`) only with `include_sdk`. |
| `get_artifact(id, version=)`, `list_artifact_versions(id)` | One artifact by its id - its newest version, or the one with the given number, the newest of those when several tasks hold it - or all of an id's versions, newest task first. |
| `artifact_version_to_write(id)` | The number the turn's task writes an artifact under. |

The conversation object (`conversation.current()`) also says when its
context was created: `get_created_at()`, the time the server reserved the
context's id. A context that is deleted and taken again under the same id is
created anew, so the time tells one use of the id from another.

`Conversation` (`aion.core.runtime.context.conversation`) asks a
subclass for four reads - when the context was created, one task, the tasks, the versions
of an artifact id - and builds the others on them; a subclass over a store
that can answer one with a query of its own overrides it. The server's
conversation overrides them all: the tasks are read in three queries however many
there are (`PostgresContextRuns.tasks`), the messages page in SQL over
`task_messages`, the artifacts are one query over `task_artifacts`. The
selection itself - which state, which role, the latest version of an id - is
shared code (`select_tasks`, `select_messages`, `select_artifacts`), so the
in-memory and the PostgreSQL stores answer alike.

An `ArtifactVersion` gives its content by kind: `text`, `data`, and `files`,
a `ConversationFile` per file part. A file reaches a task inline or, once
the server stored it, as an address: `read()` returns the bytes either way
and keeps them on the object. For a protected Aion Files URL, the SDK
requests the content with the runtime's credential and the turn's signed
attribution when available. An explicit bearer link carries its own access.
Downloads from external URLs receive no Aion credentials.
Errors and logs identify the file by name to avoid exposing bearer links.
`aion.core.a2a` reads the parts of any message or artifact the same way
(`text_of`, `data_of`, and `files_of` for its files as `ConversationFile`),
and `answer_text(task)` gives the text a task answered with, wherever the
task keeps it.

### Stored files and their links

A stored part holds in `url` the file's address. With the Aion backend it
is the version's content address (`AionFileClient.content_url`), which
works only with authorization: the receipt carries the download grant
issued with the upload as its `link`, and the part keeps no credential. So
a part the server stores also names the file. Under `aion:file` in the
part's metadata (`aion.core.a2a.files.StoredFile`) the file transformer
writes `fileId`, `fileVersionId` and `retentionExpiresAt`, whenever the
storage backend's receipt names the file and its version, and
`accessExpiresAt` only when the address is itself a link that expires; the
stub backend names no version, and its parts carry the address alone. The key is the server's: `FilePartPreprocessor` removes it from
every part of a message a caller sends, since the server later issues links
for the file it names and hands them to whoever reads the task.

`StoredFileLinks` (`aion.server.files.links`) supplies a link, through
`FileStorageBackend.renew_link`, which the Aion backend answers with a new
read grant for the same version:

| Where | What happens | On whose behalf |
| --- | --- | --- |
| The answer to `SendMessage`, and every event of its stream | Every part's address that is no working link - one that needs authorization, or a link that expires within five minutes - is replaced in a copy of what is sent. | The message's sender: the usage attribution the message activated |
| The answer to `GetTask`, `ListTasks`, `CancelTask`, `SubscribeToTask`, `GetContext` | The same. | The caller: the usage attribution the read activated; without one, the deployment's daemon |
| A push delivery of a turn (`TerminalTaskPushSender`), and of a task the shutdown settled | The same, before the event is posted. | The request the task's manager acts for when the event is sent: the message whose turn it is, or, once a cancel on this server has reached the task, the canceller |
| The push delivery of a remote cancel (`_write_cancel`) | The same. | The cancel's caller, as for its answer |
| The push delivery of a cancel for a context's deletion | The same. | Of a task running on this server, as for a turn's push - the owner's latest request; of one running elsewhere, the deployment's daemon |
| The push delivery of an abandoned task's settlement | The same. | The deployment's daemon |
| An agent's read (`ConversationFile.read`, `ConversationFile.link`) | The part's own link while it works, otherwise one supplied for it; a file the storage refuses to the turn's attribution raises `ConversationFileForbiddenError`, a file past its retention deadline or gone by the storage's word raises `ConversationFileRemovedError`, and the model helpers raise a structured file error before the model call; a link the storage service did not issue now raises `ConversationFileUnavailableError`, and the model helpers fail the turn with it. | The turn's attribution |

A turn's push asks with the carrier of the message whose turn it is, as
every other callback of the turn does. Aion issues a carrier for 24 hours
and refuses it after that, so the push of a turn that runs longer gets no
link and keeps the address; the SDK does not read the carrier's expiry.

A read carries no message, so the request handler activates the usage
attribution extension alone for it (`_declare_link_scope`), by the rules a
message follows: its URI in `A2A-Extensions` and its carrier in
`Aion-Usage-Attribution`. Other declared extensions are not verified on a
read, and a declaration that does not verify leaves the answer to ask as the
daemon rather than refusing the read; a carrier sent without the declaration
is logged once. The scope of every request is kept in `call_context.state`
(`FILE_LINK_SCOPE_KEY`, read with `link_scope_of`): for a message once it is
accepted, for a read as it starts. a2a-sdk sends a turn's pushes from the
background consumer of the task's `ActiveTask`, which serves every request
the task takes - a message queued into a running task included - so
`TerminalTaskPushSender` reads the scope when it sends
(`current_link_scope`), from the call context the task's manager holds:
a2a-sdk switches it to each request as that request's turn starts, after the
previous turn's events have all been sent, and to the canceller when a
cancel reaches the task. Push configurations are not bound to an
attribution: every webhook of the task receives what the task's owner
registered it for.

The stored task is never rewritten: it keeps the address it was written
with, and a link lives in the copy that leaves and in the process's memory.
A link is a credential to whoever holds it, so the memory keeps it for the
attribution it was issued to - told apart by a digest of its carrier, or
the daemon - and hands it out only on that behalf, until five minutes
before it expires: the link a file was stored with
(`FileUploadManager.on_stored`), for the attribution of the upload, and
every link issued later, for the one that asked. Another attribution asks
for its own. Issuing is best effort. A backend that issues no links, a
refusal, no answer within five seconds or a file past its retention leaves
the part with the address it has, and a file version whose link was not
issued is not asked about again on behalf of the same attribution - for a
minute after a refusal, for five seconds after a failure that may pass: the
storage service unavailable or not answering in time; anyone else may ask.
A reader whose part's address does not work by itself is told of such a
failure (`ConversationFileUnavailableError`) instead of fetching an address
that would refuse it. The Files API grants a link to the file's
owner - the identity of the usage attribution it was stored under - and
refuses the deployment's daemon, so an answer on the daemon's behalf, or on
that of a caller the file does not belong to, carries the part's address,
which does not download without authorization: the open item
`file-link-authority` in [open-items.md](open-items.md).

The Python runtime reads a protected content URL with an authenticated GET, including when uploads are disabled.
Files checks owner or named-reader access for the turn. A denied read raises `ConversationFileForbiddenError`.
An exact-version bearer link supplied in a message is held in the request's `FileContents` for that turn.
The task keeps the version URL, so a later turn needs its own read access. Explicit `file_link` and outbound
link delivery use the link-issuance path above.

A handler method that answers with a task, a message or an event passes it
through `_with_working_links` with its call context, and a read declares its
scope first; one added later must do the same.

### Artifact versions

The same artifact id in several tasks of a context is one artifact in
several versions, numbered from 0 in the artifact's `metadata["version"]` -
the key and the decimal-string value the ADK adapter writes too, so a client,
`GetContext` and a lookup read it alike for either kind of agent. An
executor that versions its artifacts calls
`conversation.stamp_artifact_version(event)` before it yields an artifact
event: on the first event of an artifact id it reads the context's versions
of that id (`artifact_version_to_write`) and takes the next number; chunks
and replacements of the artifact in the same turn, and the artifact in a
later turn of the task, keep the number the task already has. A caller that
does not hold the context sees no versions, so it numbers from 0.
`ContextArtifacts` has an in-memory reader and a PostgreSQL one
(`TasksRepository.find_artifact_versions`, which filters by `artifact_id`).

Two tasks of one context that run at the same time can compute the same
number; an extension that needs one run per context refuses a second one.

## Behavior evolution

`EvolutionExecutor` connects the evolution toolkit to the server and holds no
evolution logic. It imports the toolkit's module
(`aion.toolkits.behavior_evolution.plugin`) lazily: a server that does not
enable the extension never imports it, and one that enables it without the
toolkit does not start, saying "the behavior-evolution toolkit is not
installed". A missing module counts as the toolkit only when it is on the
toolkit's own path; a toolkit whose own import fails (a dependency it lacks)
is reported with that error.

Who may start an evolution is the agent's option (`EvolutionOptions`);
where its model calls go is the deployment's variable, read once when the
server starts:

| Setting | Where | Values | Default |
| --- | --- | --- | --- |
| `callers` | `aion.yaml` | `platform` - a call the platform dispatched, with an invocation token; `anonymous_session` - a client with an anonymous session token Aion issued | `[platform]` |
| `EVOLUTION_MODEL_PROVIDER` | environment | `aion` - the Aion model service on the caller's behalf; `custom` - an OpenAI-Responses-compatible endpoint; `local_session` - the operator's own Codex login on the host | `aion` |

A server the platform hosts accepts invocation tokens only, so
`anonymous_session` in `callers` admits nobody there and the same
`aion.yaml` serves a developer's machine and the platform. A developer sets
`EVOLUTION_MODEL_PROVIDER=local_session` (or `custom`) in their `.env`; a
deployment leaves it unset. A value that names no provider stops the server.

- **Created** when the toolkit is installed and the provider has what it
  needs - `aion`: `AION_CLIENT_ID` and `AION_CLIENT_SECRET`; `custom`:
  `EVOLUTION_MODEL_BASE_URL`, with `EVOLUTION_MODEL_API_KEY` when the
  endpoint takes a key - and the toolkit's own `availability()` passes (its
  settings, `codex`, `git`).
- **A new task is refused**, in this order, with the task closed `REJECTED`:
  a caller whose kind `callers` does not list - an application's own user
  among them - with `caller_not_allowed`, naming the kinds allowed; with
  `aion`, a caller the model service cannot be called for, the same way; a
  directive its model rejects with `invalid_payload`; what the toolkit's
  `preflight` refuses; and a context that already has an unfinished
  evolution task with `context_busy`, naming it. The caller comes first, so a
  caller the options do not allow learns nothing of the context.
- **A run**: the wrapper prepares the model access for the provider - the
  model service's base URL, a token minted for every call and the caller's
  attribution header; the custom endpoint, with its key read at every call
  when it has one; nothing for `local_session` - and hands the toolkit the
  context's generation - the time the context was created
  (`Conversation.get_created_at`), new when a deleted context's id is taken
  again - and the deployment's
  secret values (`deployment_secret_values`), which it masks in what it
  reports. The toolkit finds the context's `evolution-spec`, the plan a run
  may start from, in the turn's conversation itself. It yields the run's
  A2A events; the wrapper numbers the artifacts among them.
- **A cancel or a shutdown** reaches the toolkit's `cancel(task_id,
  within=)`: the run rescues its work and reports its final `evolution-run`
  report and its closing in a `WORKING` update, and the server writes the
  final status.
- **A further message** never reaches the toolkit: an evolution never waits
  for input, the server refuses a message into its running task with
  `task_busy`, and a finished task takes none. One that reaches a task left
  waiting for input is a fault: `resume` raises, and the server logs it and
  fails the task with `internal_error`.
- The extension requires the daemon extension.

## Routing: before a task exists

`AionRequestHandler._setup_active_task` runs, in this order:

1. context admission - the caller may use the message's context;
2. `verify_declared_extensions` - every extension the request declares is
   registered, enabled, available and has its requirements declared;
3. the route - which executor the message belongs to
   (`AionRequestHandler._admit_route`);
4. preprocessors (file uploads);
5. a2a-sdk's own setup, which creates the `ActiveTask`.

The executor a message addresses is the first executable extension of the
pool it activates (`AionAgentRequestExecutor.route`), or the agent's
framework executor. The message continues a task when it names one, or when
the addressed executor has the caller's newest task in the context and that
task waits for input (`INPUT_REQUIRED`, `AUTH_REQUIRED`;
`AionRequestContextBuilder.interrupted_task`): an extension's request
continues a task of that extension, any other message a task of the
framework executor. A waiting task of another executor keeps waiting, and the
message starts a task of its own. A continued task is named on the message,
so a2a-sdk takes the message as an explicit continuation and nothing decides
again.

A message that continues a task keeps the task's route,
`task.metadata["aion:routedExtension"]`, and is checked against it
(`AionAgentRequestExecutor.admit_continuation`):

- a task routed to an extension this server does not serve - another image
  during a rollout - is refused with `extension_unavailable`; the task is
  left as it is and never reaches the framework executor;
- a running task (`SUBMITTED`, `WORKING`) whose executor refuses a message
  (`TaskExecutor.message_to_busy_task`, `"refuse"` for every extension
  unless it queues) is refused with `task_busy` naming the task itself:
  a2a-sdk would serve the message as the task's next turn, and on another
  server alongside the running one.

Any other message starts a task. Its route is kept on the request's
`ServerCallContext.state` (`EXTENSION_ROUTE_STATE_KEY`); `execute` reads it
and records the URI in `task.metadata["aion:routedExtension"]`, so the next
turn and a cancel find the executor again (`TaskExecutorPool.get`) on any server.

A message that starts a turn of the framework executor - a new task, or the
reply to a task waiting for input - also takes its context for that turn
(`aion.server.tasks.turns`, see "One turn at a time in a context" in the
server README), and is refused with `context_busy` while another task's turn
holds it. A task routed to an extension takes nothing: an extension does not
write the framework state, so a directive is not refused because the agent
is answering in its context, and a message to the agent is not refused
because an extension's task runs there.

A refusal here is raised before a2a-sdk creates or changes a task. It is an
a2a-sdk `InvalidParamsError` whose `data` carries `code` and `retryable`,
and for `task_busy` the task's id under `taskId` (for `context_busy` the
task whose turn holds the context, when it is the caller's own); a2a-sdk sends `data` as
the `metadata` of a `google.rpc.ErrorInfo` detail, whose values are strings,
so `retryable` is `"true"` or `"false"` (`refusal_data`). A unary send
answers with the JSON-RPC error; a streaming send answers with the error as
the stream's only event.

| Refusal | `code` | `retryable` |
| --- | --- | --- |
| an extension the registry marks unavailable (`verify_declared_extensions`) | `extension_unavailable` | `"true"` |
| a message into a task whose extension this server does not serve | `extension_unavailable` | `"true"` |
| a message into a running task whose executor refuses one | `task_busy`, with the task under `taskId` | `"true"` |
| a message that would start a turn of the framework executor while another task's turn holds the context | `context_busy`, with that task under `taskId` when it is the caller's own | `"true"` |

The codes the server reserves and their fixed `retryable` live in
`aion.core.a2a.codes`. `invalid_payload` is the one code for any invalid
extension input: a client answers it the same way for every extension - fix
the request, do not retry - so an extension adds a code of its own only for
a refusal a client can act on differently.

## Turns

`AionAgentRequestExecutor` drives every turn the same way, whichever
executor runs it, and keeps a record of the turns running in this process.

### Outcome

A turn's events go to the pipeline, which stores files given as bytes,
adds each thought to the task's
thoughts, gives a completed task that produced only messages its answer
(`aion:assistant-answer`), and moves the task to `WORKING`. A turn ends where its executor ends it; what the server writes:

- a turn that raises `ExtensionRejection` is closed `REJECTED` with the
  refusal;
- a turn that raises an error carrying a `public_reason` - the agent's
  `TaskFailedError`, an SDK error naming what the deployment lacks - is
  closed `FAILED` saying so; any other error is a crash: logged with its
  traceback, the task closed `FAILED` with `CRASH_REASON`, which names the
  task id and points at the log;
- a file that could not be stored fails the task; a framework executor is
  asked to forget the event (`discard_undelivered`).

A task of an executable extension carries its outcome in the extension's
error shape, with the code: the refusal's, `internal_error` for a failure,
`server_shutdown` for a shutdown. Nothing is written over an outcome the
turn already reported. A turn that ends without a final status leaves its
task as it was, as a framework's does; an abandoned task is settled later
([Abandoned tasks](#abandoned-tasks)).

### Cancel

`CancelTask` always answers with a task that has an outcome, as in a2a-sdk.

- **The turn runs on this server.** a2a-sdk calls `cancel` under its lock on
  the task; the request executor asks the turn's executor to stop it
  (`TaskExecutor.cancel(config, within=CANCEL_GRACE_SECONDS)`). An executor
  that cannot stop a turn (`UnsupportedOperationError`, the default) is not
  waited for: `CANCELED` is written into the cancel's queue at once. One that
  can is given up to 15 s: what the turn yields while it stops reaches the
  task, and when the turn ends the run closes the task `CANCELED` through its
  own queue, so the stream open on it closes with it - unless the turn closed
  the task with an outcome of its own first, which `CancelTask` then answers
  with. Past the grace period `CANCELED` is written into the cancel's queue;
  a2a-sdk then cancels the turn. The wait is short because it holds the lock:
  a `SubscribeToTask` that arrives meanwhile is answered without the lock
  (`AionRequestHandler.on_subscribe_to_task`).
- **The turn runs on another server, or nowhere.** The task's executor is
  told (`within=None`); a2a-sdk writes `CANCELED` over the stored version and
  answers at once; `AionRequestHandler._write_cancel` sends its push
  notification. The server running the turn follows the task's journal and
  sees the `CANCELED` almost at once, when PostgreSQL announces the write
  (within the 0.5 s poll interval while its notifications do not arrive,
  and within about 10 s when a server of an earlier version wrote it,
  `aion.server.tasks.event_stream`): it asks the executor to
  stop with `within=CANCEL_GRACE_SECONDS` and waits for the turn as a cancel
  there does, and tears down a turn that does not end by then. Nothing the
  turn yields after the `CANCELED` is written into the task. A durable write
  of the turn that comes first meets the version conflict instead: a2a-sdk
  cancels its producer, and the turn, torn down before its outcome, asks its
  executor to stop (`within=None`).
- **Only the usage attribution is activated.** A cancel runs with the
  caller's usage attribution, activated by the rules of a read
  (`attribution_runtime_context`): its URI in `A2A-Extensions` and its
  carrier in `Aion-Usage-Attribution`. No other extension is: a daemon named
  in `A2A-Extensions` has no payload on a cancel and must not fail it, and a
  declaration that does not verify leaves the cancel to run as the
  deployment's daemon rather than refusing it.

### Stopping

A turn is asked to stop at most once. `within` tells the executor how many
seconds from the call the server waits for the turn to end:
`CANCEL_GRACE_SECONDS` for a caller's cancel, the turns' window of the
shutdown budget at a shutdown, and None when it waits for none - a turn torn
down, a run without a consumer, a cancel of a task whose turn does not run
here.

- **Server shutdown.** `AION_SHUTDOWN_TIMEOUT` (seconds, 25 by default) is
  the agent's shutdown budget: `aion serve` gives every agent that long, all
  of them at the same time, before it kills them, and the agent divides it
  among its steps (`aion.server.shutdown.ShutdownBudget`). The agent's
  uvicorn server (`_AgentServer` in `aion.server.server`) stops listening and
  closes idle connections, then runs `AppFactory.stop_turns`: every turn
  running in the process is asked to stop, with the turns' window as
  `within`, all at once, and the turns whose executor can stop them are
  awaited together for that window (`AionAgentRequestExecutor.stop_turns`).
  A stopped turn that ends without an outcome is closed `FAILED` coded
  `server_shutdown` (retryable) through the run's queue, so the stream open
  on the task, a push and the store all get it. uvicorn then waits for the
  connections still open (`timeout_graceful_shutdown`) and cancels them, and
  the drain of the active tasks settles a turn that did not stop as `FAILED`
  with `aion:settledReason=server_shutdown` and pushes it; what such a turn
  did not save is lost with the process. Of the default 25 s the turns get
  15, uvicorn 5, the settlement 2 and the rest of the cleanup 3. A smaller
  budget shrinks the last three - uvicorn at most 20 % of it - and the turns
  get the rest, at least 1 s; below 10 s the agent logs a WARNING at startup.
  A larger one goes to the turns. A deployment sets the variable a few
  seconds below its platform's stop timeout (Kubernetes
  `terminationGracePeriodSeconds`, `docker stop -t`), so the server finishes
  its shutdown before the platform kills it.
- **A run without a consumer.** When the consumer of a run's events fails -
  a store write that is not a version conflict, the store unreachable -
  a2a-sdk closes the run's queue and drops whatever the run writes after it,
  without stopping the run. Before each event the request executor checks
  `EventQueue.is_closed()`; once the queue is closed it asks the executor to
  stop, logs it, and ends the turn without writing. The task keeps what
  a2a-sdk wrote for it: `FAILED`, or the active state, which a cancel ends.

### Abandoned tasks

A task in `SUBMITTED` or `WORKING` with no durable write for longer than
`AION_STALE_TASK_TIMEOUT` (seconds, 3600 by default, `0` off) is taken for
abandoned: its server died or hung. `aion.server.tasks.abandoned` settles it
`FAILED` with `aion:settledReason=task_abandoned`; a task routed to an
executable extension also gets, as its status message, the error a failed
turn closes with (`code` `task_abandoned`, `retryable` true, schema
`{uri}#ExtensionError`), so its client reads both alike. There is no lease
and no heartbeat, only the time of the task's last write, read on the
database's clock. The write is the one a2a-sdk's remote cancel makes - at
the version read, with its journal event, then a push notification - so a
task written in the meantime keeps its state, and a turn still alive on some
server is stopped as after a remote cancel.

Two places settle, on every server, never a task whose turn runs in their
own process and never one waiting for input:

- a message that names an abandoned task
  (`AionRequestHandler._settle_if_abandoned`); the message is then refused
  as one into a task that has an outcome;
- a background sweep over the agent's tasks every 60 s, or every half of a
  smaller timeout (`AionRequestHandler.sweep_abandoned_tasks`, started by the
  app's lifespan). A stale task whose turn runs in this process is logged as
  a WARNING and left: it is alive here, however silent. One server at a time
  sweeps an agent: with PostgreSQL a sweep takes an advisory lock
  (`pg_try_advisory_xact_lock`, keyed by the agent id) without waiting and
  holds it for the whole sweep, and a server that finds it held skips that
  sweep (DEBUG log) and tries again at the next interval.

An abandoned task keeps its context's unfinished task for an extension that
runs one task per context until it is settled. A turn that runs longer than
the timeout without yielding a durable event - a status, a message, an
artifact - is taken for abandoned by the other servers of the agent; an
executor writes a status now and then during long work.

## Testing

`tests/support/executors.py` holds `FakeFrameworkExecutor`, a framework
executor whose turns are the callables a test gives it, and
`request_executor`, the request executor over it and any extension
executors.

`tests/support/scripted_executor` holds an extension's executor that yields
what its script says, `ScriptedExecutor`, registered under its own URI with
a script event of its own. A turn's script is the `Script` the executor was
built with in a unit test, or the `ScriptPayload` a request carries
(`scripted_message` builds one). Its outputs are A2A events or their JSON
form (a status update, an artifact, an error); a script can also refuse
before it yields anything, crash after some outputs, look an artifact up in
its context, or wait for `cancel()` - writing on a tick meanwhile, and then
reporting the `within` it was given as `stopped_within` in its object and
ending without an outcome, ending `COMPLETED`, or not ending at all. It
numbers and looks up its artifacts with the turn's conversation
(`aion.core.agent.conversation`), as an extension's executor does; a turn it
runs without one, outside the request executor, neither numbers nor finds. A script with `report` has a turn say what the
executor was handed: how the turn began, its task, the object the task held
and every `cancel()` it was asked for - which is how a scenario, whose server
is another process, reads the record.

`fake_toolkit/` holds a stand-in for the evolution toolkit's module, scripted
the same way through the directive. With that directory on `sys.path` -
`PYTHONPATH` for a server process - the SDK's evolution wrapper finds it as
the installed toolkit; the real one, possibly private, is never installed in
the SDK's CI.

| Suite | Where | What |
| --- | --- | --- |
| unit | `tests/unit/server/agent/test_turns.py` | the turn for every executor: outcome, refusal, crash, resume, cancel and its grace period, a turn torn down, a run without a consumer, the route, a message into a running task by the executor's `message_to_busy_task`, the conversation every turn reads, shutdown |
| unit | `tests/unit/server/agent/test_request_executor.py`, `tests/unit/server/core/test_preprocessor_ordering.py` | the pool's routing in `execute` and `cancel`, the route of a new and a continued task |
| unit | `tests/unit/server/agent/extensions/` | registration, creating the executors and the options of `aion.yaml`; artifact versions and their lookup; the evolution wrapper with the stand-in toolkit and without it |
| unit | `tests/unit/server/tasks/test_conversation.py` | the conversation of a turn over the server's stores: its tasks by state and count, its messages by role, task and count, its artifacts, its generation, artifact versions, a caller that does not hold the context, a context being deleted, a read outside a turn |
| unit | `tests/unit/core/agent/test_conversation_reads.py`, `tests/unit/core/a2a/test_content.py` | the reads every conversation builds on its four store reads, the content of an artifact and a message, reading and downloading a file, the answer of a task, the conversation a test installs |
| unit | `tests/unit/server/test_server.py`, `tests/unit/server/test_shutdown.py` | the order of a shutdown, `AION_SHUTDOWN_TIMEOUT` and its division among the steps |
| unit | `tests/unit/server/tasks/test_abandoned.py`, `tests/unit/server/core/test_request_handlers.py` | what is abandoned and what its settlement writes, a message into an abandoned task |
| integration | `tests/integration/server/tasks/test_extension_admission_postgres.py` | a refusal closes its task `REJECTED`; a message into a running extension task refused on every server; a message into an extension's task on a server without the extension refused; an abandoned task settled by a message, the server still running it stopping the turn as a cancel would; a cancel on another server stopping a turn that writes nothing |
| integration | `tests/integration/server/tasks/test_context_artifacts_parity.py`, `test_context_runs_parity.py`, `test_abandoned_tasks_postgres.py` | artifact versions, who holds a context, its generation and its tasks, the settlement - on the in-memory store and on PostgreSQL |
| scenarios | `tests/scenarios/core/test_evolution.py` (`TAGS=evolution`) | evolution through a real `aion serve` with the stand-in toolkit: the standard path and the object in the task, numbered artifact versions, refusals as `REJECTED` tasks, a server without the toolkit that does not start, a cancel, the grace period, `context_busy` and `task_busy`, a directive beside the agent's waiting question, a directive into an evolution task left waiting failing it |
| scenarios | `tests/scenarios/persistence/test_evolution.py`, `tests/scenarios/distributed/test_evolution.py`, `tests/scenarios/distributed/test_abandoned_tasks.py` | the versions across a restart, a shutdown, a small shutdown budget; `context_busy`, `task_busy`, `extension_unavailable` and a remote cancel across servers; abandoned tasks |

The evolution toolkit is tested in its own repository; see
[Continuous integration](ci.md#executable-extensions-and-toolkits).
