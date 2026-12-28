# aion.server

Implementation of an A2A protocol server that wraps an agent written with a
supported framework.

Installed with one of the agent server extras — `pip install
"aionto-sdk[langgraph-server]"` or `pip install "aionto-sdk[adk-server]"`,
depending on the framework the agents are written with. The subpackage itself
ships in every installation; the extra is what brings the `a2a-sdk` server
stack, Starlette and FastAPI it is built on.

The server extras require `sse-starlette>=3.0.0`. A process can serve
streams on successive event loops without reusing a shutdown event bound
to a closed loop. Tests should exercise this without resetting library state.

This subpackage exposes an `AppFactory` that assembles the agent application on
top of the Google `a2a-sdk` and Starlette.

Graphs are registered based on an `aion.yaml` file located in your project
root. For detailed configuration options and examples, see the [Aion YAML
Configuration Guide](https://docs.aion.to/sdk/python/configuration/aion-yaml).

Custom HTTP endpoints are added through `AppRegistry`: the agent module
registers its own FastAPI routers before the server starts, and the factory
mounts them on the application it builds. Those routes are the application's:
they choose access policy. Import `get_http_invocation` from `aion.server.auth`
and pass the request. A verified caller can be anonymous. Require
`is_authenticated_user` for any signed-in Aion user or
`workspace_membership_verified` for a member of the deployment's workspace.
Previews and interactive proxy links require sign-in. Both carry a signed
membership result on each request. Use the first SDK release after 0.2.3
with the browser invocation contract (v2) for these checks. Rebuild and
redeploy the agent with that SDK before sharing a browser link.
Programmatic requests can identify a user but do not verify membership. The signed HTTP
credential binds the method, decoded path, raw query, agent and usage carrier.
Unverified forwarding cannot start SDK callbacks. Direct application credentials
remain available to the handler. A router with a path the server
already serves is not mounted, and a request on a path the server routes to
its own endpoint stays protected.
`aion.yaml` declares agents and the
MCP proxy, and rejects any other key - see the [AppRegistry
guide](https://docs.aion.to/sdk/python/extensibility/app-registry).

## Request traces

The server extracts the A2A traceability extension with the W3C trace
context propagator. The default OpenTelemetry sampler respects the remote
parent's sampling decision. Unsampled turns still carry a trace ID, span ID
and ordered trace state on model and MCP calls. Baggage stays separate.

## Hosted runtime identity

The control plane can supply `AION_RUNTIME_ATTEMPT_ID` with `VERSION_ID`.
Both must be UUIDs. The attempt identifies one exact hosted runtime input;
replicas share it, and a replacement input gets a different attempt. The SDK
does not generate this identity or read it from incoming requests.

After startup environment preparation, the proxy and each agent capture an
immutable identity. Registration captures the same input before its retry
loop and sends it as the optional `runtimeAttemptId` GraphQL argument.
Manifest and system-health responses include
`runtime: {"versionId": "...", "runtimeAttemptId": "..."}`. Origin responses
carry `Aion-Runtime-Attempt-Id`; the proxy preserves an agent's header when
forwarding and never substitutes its own for missing or older agent proof.

With no attempt configured, registration omits that argument and responses
omit the runtime identity and header. This keeps remote runtimes and older
control planes compatible. A configured malformed attempt or missing Version
UUID fails startup instead of silently reverting to registration without proof.

## Who a task belongs to

Every task belongs to one owner: the caller who started it. The owner is
what `AionAgent.owner_resolver` names for a request's `ServerCallContext` - by
default a2a-sdk's `resolve_user_scope`, the user's name. `AppFactory` builds
the task store with that same resolver and refuses to start if a store was
built with another, so the tasks table's `owner_scope` and the task's push
notification configs always name the same owner.

The framework state behind the tasks - LangGraph's checkpoint `thread_id`,
ADK's session - belongs to the conversation (`StateScope`). A
private conversation is its caller's, and its state owner is that same owner.
A conversation Aion routes through its gateway, named by a verified
invocation token, is shared: its state is keyed by the receiving agent
identity and the edge environment (`aion.gateway:<identity>:<edge>`) and the
context, so every participant's turn sees the same conversation, while each
task - reading, continuing, cancelling it, its push configs - stays its
initiator's. What an agent keeps across conversations - a LangGraph store,
an ADK memory service, ADK's `user:` state and `user:` artifacts - is its
caller's for a private conversation, in all of their conversations, and the
conversation's own for a gateway one (`memory_owner`): every conversation of
the receiving agent in its environment, with any user, shares that state
owner. Context admission keeps a context private or shared, never both (see
below).
A custom resolver is passed to the agent:
`AionAgent.from_adapter(..., owner_resolver=...)`; it receives the request's
`ServerCallContext`, whose user is the caller described below.

### Where the user comes from

Every request to an agent's server needs a verified caller - the JSON-RPC
endpoint, the OpenAPI schema and any route the SDK or a plugin adds alike.
Only the public paths are open without one: the agent card, health and the
configuration schema, which a client or a probe reads before it has a caller.
Routes an application adds through `AppRegistry` follow the application's own
policy (see above). The agent card declares the bearer scheme in its
`securitySchemes`; Aion's tokens are issued by the Aion control plane. A
request without a verified caller is answered `401` before its body is read,
and the agent never runs.

A refusal is always `401` with an RFC 6750 `WWW-Authenticate: Bearer`
challenge (`error="invalid_token"` when a token was presented), or `503` with
`Retry-After` while the verification keys have not loaded or could not be
fetched to look up the token's key. Its body is written
in the error format of the transport the path belongs to:

| Path | `401` body | `503` body |
| --- | --- | --- |
| JSON-RPC endpoint | JSON-RPC error `-32051` `Unauthorized`, `data.detail` | JSON-RPC error `-32603`, `data.detail`, `data.retryable: true` |
| Context HTTP+JSON routes | `application/problem+json`, `title` `Unauthorized`, `detail` | `application/problem+json`, `status` `503`, `detail` |
| Anything else | `{"error": "unauthorized", "detail": ...}` | `{"error": "unavailable", "detail": ...}` |

The JSON-RPC error answers `id` `null`, since the body is never read.
`-32051` (`AuthenticationRequired` in `aion.server.core.errors`) is returned
for every JSON-RPC method, not only the Context ones. It is Aion's own code:
Aion assigns its JSON-RPC errors from `-32050` to `-32099`, while a2a-sdk
assigns its own upward from `-32001`, and the Context extension's table lists
`-32010` for missing authentication - the next code a2a-sdk would take. The
problem
details carry no `type`, which the specification does not define for these
statuses.

Where the caller may come from is the server's mode:

| Mode | Selected by | Served |
| --- | --- | --- |
| Hosted | `DEPLOYMENT_ID` set | invocation tokens only |
| Strict | `AION_REQUIRE_INVOCATION_AUTH=true`, not hosted | invocation tokens only |
| Remote or local | neither | anonymous session tokens; invocation tokens when `AION_CLIENT_ID` is set; the application's own authenticated user |

The bearer token chooses the path by what it claims to be, never by whether a
check failed. A token with an Aion `typ` header is verified in full; if it
does not verify the request is refused, whoever else the request could have
been served as. A token without an Aion `typ` but with an Aion `token_use` is a
damaged Aion token and refused. Anything else - no token, or the
application's own credential - is served as the user an authentication
middleware of the application installed in front of `AionAuthMiddleware`,
when the mode allows it and that user `is_authenticated` with a non-empty
`display_name`. The name becomes the owner of the request's tasks and state as
it is: keeping it unique, and apart from Aion's `aion:v1:` subjects and the
`aion.gateway:` keys of shared conversation state, is the application's
contract - the SDK adds no prefix, and two equal names are one owner. The
name has to be stable from request to request and non-empty; it need not be a
UUID or have the shape of an Aion principal. Such a user is a private caller
with no gateway rights. A token stripped of both its `typ` and its
`token_use` cannot be told from an application's credential; whatever the
application's authentication makes of it, it carries no Aion rights.

Any bearer token longer than 8 KiB (8192 bytes of UTF-8) is answered `401`
before anything reads or routes it - an application's own credential too, and
its user is not served instead. An application whose credentials can be
longer has to keep them out of the `Authorization: Bearer` header of requests
to the agent's server.

`AppFactory` builds a `TokenVerifier` (`aion.server.auth.build_token_verifier`)
and hands it to `AionAuthMiddleware`, which it installs outside the server's
other middlewares. The middleware installs the caller the way Starlette's
authentication does: an `AuthenticatedCaller` as `request.scope["user"]` and
`authenticated` credentials as `request.scope["auth"]`. a2a-sdk's
`DefaultServerCallContextBuilder` makes them `ServerCallContext.user` and
`state["auth"]`, and `resolve_user_scope` makes the token's `sub` the owner.
The caller is typed: its `principal` (type and ID), `credential` (invocation
or anonymous session), `assurance` - what Aion established about it, so a
verified session or provider sender is never taken for an account login - and,
for an invocation, the `gateway` coordinates it was routed through. The
distribution a request came through is its channel, not its owner. A verified
Aion token replaces whatever user and credentials a middleware in front of
`AionAuthMiddleware` set.

Both kinds of token are ES256-signed JWTs with the one key Aion publishes; the
protected `typ` header tells them apart.

| | Invocation token | Anonymous session token |
| --- | --- | --- |
| `typ` | `aion-invocation+jwt` | `aion-session+jwt` |
| `aud` | exactly this server's `AION_CLIENT_ID` | exactly `urn:aion:a2a:anonymous-session` |
| `token_use` | `a2a_invocation` | `anonymous_session` |
| `sub` | the initiating principal | an `AnonymousSession`, its ID the session UUID |
| `assurance` | `account`, `runtime`, `provider`, `session`, `internal` or `unattributed` | `session` |
| Gateway claims | `owner_agent_identity_id`, `edge_agent_environment_id`, `terminal_agent_environment_id`, lowercase UUIDs | none |
| Lifetime (`exp` − `iat`) | 1 hour | 30 days |
| Server deployed by the Aion platform | accepted | refused |
| Any other server | accepted when `AION_CLIENT_ID` is set | accepted |

Both also need `iss` = `AION_API_CLIENT_AUTH_ISSUER` (default `aion.io`),
`contract_version` = 1, and integer `iat` = `nbf`. `sub` is canonical,
`aion:v1:<PrincipalType>:<unpadded base64url of the ID>` (`aion.server.auth.Principal`),
with a non-empty ID of at most 1024 bytes of UTF-8. The ID formats the
contract fixes are checked: `AnonymousSession` and `ExternalIdentity` IDs are
lowercase UUIDs, and an `ExternalSender` ID is
`v1:<provider>:<encoded-tenant>:<encoded-sender>` - a lowercase provider label,
then the provider's tenant and sender IDs, each unpadded base64url of its exact
UTF-8. The tenant is part of the sender's identity; whether the tenant exists
and the sender belongs to it is Aion's to establish before it signs, and the
SDK does not ask the provider. Any other type's ID is opaque and
case-sensitive: the agent and system principal types and their formats are
Aion's backend contract, not a closed list in the SDK. Assurance is read from
its own claim, never inferred from the principal type; the one rule tying
them is that `session` assurance belongs to an `AnonymousSession` principal
and no other. The header carries `alg`, `typ` and `kid` and nothing else -
`jku`, `x5u`, `jwk`, `crit` and `zip` are refused - and no member appears
twice in the header or the claims. Times are checked with 30 seconds of
tolerance; nothing else is. A kind a server does not accept is refused before
any key is looked up, and the reason in the `401` never quotes the token.

A server is hosted when `DEPLOYMENT_ID` is set. It has to be the deployment's
UUID: a malformed or empty value stops the server instead of being read as
"not hosted". A hosted or strict server without `AION_CLIENT_ID` does not start
either.

The keys are the JWKS at `{AION_API_HOST}/runtime/a2a/verification-keys`, a
public endpoint that needs no credentials (`JwksKeySource`). It has to be
HTTPS, or plain HTTP to a loopback address for development:

- The keys load at startup. A token whose `kid` is loaded never causes a fetch,
  and nothing is fetched on a timer.
- Only EC P-256 keys for ES256 are kept, without a private part, and only under
  a `kid` that is the key's RFC 7638 thumbprint. A `kid` published twice is
  ambiguous and used for neither.
- A token whose `kid` is not loaded is how a new Aion key shows up. If the
  token could be valid - a `kid` in thumbprint form and, read without the
  signature, this server's `iss` and `aud` and an `exp` that has not passed -
  the request waits for a fetch that starts after it arrived, and is verified
  with the key it brings. Otherwise it is refused at once, without a fetch.
  Waiting requests share one fetch, and fetches start at least 5 seconds apart
  (`REFETCH_INTERVAL_SECONDS`), so a stream of forged tokens costs at most one
  request to Aion every 5 seconds and a real one waits at most about 10.
- A successful fetch replaces the whole set: a key Aion no longer publishes no
  longer verifies. A failed one keeps the keys there are; the request whose
  key it was fetched for is answered `503` with `Retry-After`.
- A fetch has 5 seconds in total, reads at most 64 KiB, follows no redirect and
  sends `Cache-Control: no-cache`, so a cache on the way does not serve an old
  set.
- Until keys load, a request is answered `503` with `Retry-After`, never let
  through unchecked. It may start a new fetch, at most one a second; concurrent
  requests share it. The first failure in a row logs a warning, repeats log at
  debug. A change of the key set is logged at info with the `kid`s added and
  removed.

The startup log says whether the server is hosted on the Aion platform.

Other headers name nobody. `ServerCallContext.tenant` is not a source either:
the JSON-RPC dispatcher copies it from the request's own `tenant` field, which
the client chooses, and the default resolver ignores it. There is no `/docs` or
`/redoc`.

Finding an interrupted task through its `contextId` goes through the same
owner filter as everything else: a caller continues its own interrupted task,
and only one of the executor its message addresses - an executable
extension's request a task of that extension, any other message a task of the
agent's framework; a waiting task of another executor keeps waiting and the
message starts a new task.
The Context extension (`GetContexts`, `GetContext`, `DeleteContext`) answers
by context binding instead - see [Contexts](#contexts) below. Only a call
without a `ServerCallContext` - from Python code that holds the handler -
reads no history at all.

### What is isolated

Every A2A operation is limited to the caller's owner, on the in-memory and
the PostgreSQL store alike: `SendMessage` and `SendStreamingMessage`
(including a `taskId` to continue), `GetTask`, `ListTasks`, `CancelTask`,
`SubscribeToTask` and the push notification config methods. Another owner's
task answers as if it did not exist. The Context extension's methods are
limited to the contexts the caller is bound to. Each request path carries its own `ServerCallContext` down to the
store; the server refuses to run one without it rather than treat it as
unscoped. The token is a header, so every method names its caller the same
way, whether or not it has `params.metadata`.

An invocation with `unattributed` assurance has no individual access. Its
subject is attribution Aion keeps for audit - the common `ExternalAnonymous` -
shared by everyone who arrived anonymously, so it tells no initiator from
another (`aion.server.auth.has_individual_access`). It starts a task in its
gateway conversation and follows it on the same request; every later reach is
refused as if no task existed: `GetTask`, `CancelTask`, `SubscribeToTask`,
continuing a task, the push notification config methods and finding an
interrupted task through its `contextId`. `ListTasks` and `GetContexts` answer
empty, `GetContext` answers `ContextNotFound`, and `DeleteContext` changes
nothing.

### Who may use a context

A context ID is chosen by the client, but the framework state keyed by it -
LangGraph checkpoints, ADK sessions - outlives every task in it. So before a
message does anything, its caller is admitted into the context
(`aion.server.tasks.admission`). The first message reserves the context for
its holder; a message from anyone else is answered `TaskNotFound`, the same
error as for a task that does not exist, whoever holds the context:

| Holder | Who | Shares the context with |
| --- | --- | --- |
| private | an anonymous session, the application's own user | nobody: its owner scope alone |
| shared | a verified Aion invocation | every invocation of the same gateway conversation: the same receiving agent identity and edge environment |

A context is one or the other, never both, and its holder never changes.
Admission comes first in `SendMessage` and `SendStreamingMessage`, ahead of
extension verification, preprocessing (file uploads), push configuration and
the task, so a refused message leaves nothing behind - no task, no push
config, no reservation - and every executor runs behind it. A
message that continues a task takes the task's context: the task has to be
the caller's own, and a `contextId` sent with it has to match. A message with
neither gets a new context ID, reserved like any other. In a shared context
each participant still owns only their own tasks.

A reservation is not released when the agent fails, when the process dies or
when task rows are deleted, because the framework state may still be there.
Only `DeleteContext` ends it, once that state is gone too - see
[Contexts](#contexts). Reservations live beside the task store: in PostgreSQL
(`context_reservations`, keyed by agent and context, so several servers of
one agent agree and several agents share a database) or in the process for
the in-memory store. An agent that brings its own checkpointer or session
backend outside the SDK's database keeps that state's lifetime in step
itself.

#### Contexts from before reservations

A database that already holds conversations when reservations are introduced
(migration `006`) has nothing that says who may continue them: owners were
recorded per task, and a shared conversation's gateway coordinates not at
all. So every existing context is closed - reserved `blocked` for its agent,
admitted into by nobody - whoever its tasks name and however many there are.
Its data is found in the tasks table, in the LangGraph checkpoint tables
(`aion_langgraph`) and in the ADK session tables (`aion_adk`) of the
deployment's schemas, behind its `POSTGRES_SCHEMA_PREFIX` when it has one, for
the frameworks whose tables the database has. Nothing is moved or deleted: the
old tasks stay readable by their owners through the usual owner filter, and
the old framework state stays where it was. Only new messages into an old
context are refused, with the same `TaskNotFound`; new context IDs work as
always.

State saved before it carried the agent - a LangGraph checkpoint whose
`thread_id` is the context ID alone, an ADK session under the shared
`default-user` - names no agent to reserve for. The first message into such
a context is refused instead, whatever agent it is for, before the context is
reserved and before any task, upload or push config. Nothing a current server
writes takes that shape, so two servers reserving a new context cannot
disagree about it.

Stop every process of the previous version, run `aion db migrate`, then
start the new version. An old process writing during or after the migration
creates tasks and state without reservations. The check at first use cannot
recover those reservations.

### One turn at a time in a context

The framework state of a context - its LangGraph thread, its ADK session -
is the conversation every turn reads as it starts and adds to as it goes.
Two turns writing it at once lose one of them: LangGraph keeps the thread as
the last writer left it, and ADK interleaves the two exchanges. So the agent
answers one turn at a time in a context (`aion.server.tasks.turns`), on one
server or many:

- A message that starts a turn of the agent's framework executor - a new
  task, or the reply to a task waiting for input - takes the context for
  that turn once it is admitted (`AionRequestContextBuilder.build`), before
  a2a-sdk creates or changes a task. The turn is recorded in the context's
  reservation: `turn_task_id` and `turn_taken_at` in `context_reservations`,
  or the same fields in the process for the in-memory store. Taking a free
  context is one conditional write, so of two messages sent at once, on any
  servers, one takes it.
- While another task's turn holds the context, the message is refused with
  `context_busy` and leaves nothing behind - no task, no push config, and its
  uploaded files are withdrawn: JSON-RPC `-32602` whose `data` carries `code`
  `context_busy`, `retryable` `"true"` and, under `taskId`, the task whose
  turn holds the context when that task is the caller's own. The caller can follow that task to its end
  or cancel it, and send the message again. A participant of a shared context
  is not told another participant's task.
- A message into the task whose turn holds the context is not another turn:
  a2a-sdk queues it as that task's next turn. The queued turn takes the
  context again as it starts; should another task's message take the
  context in between, the queued turn is not run.
- The turn releases the context as it ends. A task waiting for input holds
  nothing: the reply takes the context as any next turn does.
- A context is also free once the task whose turn holds it has ended -
  completed, failed, cancelled or rejected - so `CancelTask` frees the
  conversation at once, on any server, and the next message can follow the
  cancel without waiting. A cancelled turn on another server stops within the
  journal's poll interval (see [Several servers of one
  agent](#several-servers-of-one-agent)); until then every write of the
  framework state first checks that the turn still holds its context
  (`check_turn_holds_context`, in `LinkedFilesSaver.aput` and `aput_writes`
  and in `TurnSessionService.append_event` and `append_events`), and a turn
  that lost it stops on `ContextTakenError` without writing.
- A server that stops between taking the context and storing the task leaves
  a turn with no task. A turn that ends waiting for input and does not release
  the context - the server stops first, or the release fails - leaves a turn
  of a task waiting for input. Either is ignored once it is
  `LEFT_TURN_SECONDS` (60) old; until then a waiting task's turn may be its
  reply's, which takes the context before the task is working again. The
  reply of a task left holding the context that long takes it again with a
  new time. A server that dies during a turn leaves the task `WORKING` and the
  context held until the task is cancelled or settled `task_abandoned` (see
  `AION_STALE_TASK_TIMEOUT`). A server that stops cleanly fails its running
  tasks with `server_shutdown`, which frees their contexts.

Tasks of executable extensions do not write the framework state and take no
turn; an extension that runs one task per context keeps that rule itself.
The check before a write is a separate read of the reservation, so a write
that starts within milliseconds of another turn taking the context can still
land; in ADK such a write can make the new turn fail with
`StaleSessionError`. Servers of an earlier SDK version neither take nor check
the turn, so while they serve beside current ones a second turn can start on
them.

A server whose event loop stops making progress answers nothing and keeps
holding the contexts of its turns. Give the agent's pods a liveness probe on
the agent's `/health/`, which answers from the same event loop as the turns -
under `aion serve`, through the proxy at `/agents/{agent_id}/health/`, since
the proxy's own `/health/` and `/health/system/` answer `200` whatever the
agents do - so a stuck server is restarted; its tasks are then cancelled or
settled like those of a server that died.

### Contexts

The Context extension (<https://docs.aion.to/a2a/extensions/aion/context/1.0.0>)
lets a client that talks to this server directly list, read and delete its
conversations. It is declared on the agent card and needs no activation. The
three methods are served over JSON-RPC by name and over HTTP+JSON by path,
relative to the A2A endpoint:

| Method | HTTP+JSON | Result |
| --- | --- | --- |
| `GetContexts` | `POST /contexts:get` | the caller's contexts, most recently active first |
| `GetContext` | `POST /context:get` | context metadata and a creation-ordered page of whole A2A tasks |
| `DeleteContext` | `POST /context:delete` | `{"contextId": ...}` |

A request without a verified caller is refused before any method runs: `401`
with JSON-RPC error `-32051` on the JSON-RPC endpoint, and `401`
`application/problem+json` on the HTTP+JSON routes (see *Where the user comes
from*).

**Bindings.** Admission binds every caller it admits to the context, by owner
scope (`context_bindings` in PostgreSQL, the reservation entry in memory). A
private context has one binding, a shared gateway conversation one per
participant. A caller sees a context exactly while it is bound to it; any other
context - another caller's, or one that does not exist - is answered alike:
`ContextNotFound` (`1000`, HTTP `404`) for a read, success for a delete. A
caller without individual access is never bound. A bound caller reads the tasks of all participants. `GetContext` selects the
newest `pageSize` tasks (default 50, range 1–100) and returns them oldest first.
Pass `nextPageToken` as `pageToken` to read older tasks. An empty token marks the
final page. Each task contains its real ID, current status and full recorded
conversation history. A completed task ending in a user message can gain one
reply from its Assistant Answer or final Stream Delta in the returned history.
This applies on either artifact setting and leaves the stored task intact.
Set `includeArtifacts` to true for every current artifact
under its owning task, including final streams. Context activity covers all
visible tasks. The direct SDK server has no generated title or summary.

**Deletion.** `DeleteContext` removes the caller's binding. While another
caller is bound, that is all. Removing the last one makes the deletion durable:
the reservation becomes `deleting`, and no message is admitted into the context
until it ends. Then every active task of the context, whoever owns it, is
cancelled through the ordinary cancellation path, in groups of ten; once all
are terminal the framework state - LangGraph checkpoints, ADK sessions and
the version numbers ADK's artifact service gave - is deleted under the
context holder's state scope, and the tasks, their messages, artifacts,
versions, journal events (`task_events`), push configurations and the bindings
are removed in one storage step. The reservation becomes `deleted`, and the next
message with that context ID reserves it afresh: a new conversation, with
nothing of the old one. What a framework keeps under the memory owner
(`memory_owner`) - a LangGraph graph's store, an ADK agent's memory and its
`user:` state - stays. A gateway conversation's memory owner names its
context, so a new conversation with that context ID finds what the deleted
one kept there.

**Retention.** A context keeps its whole history for as long as it lives:
every task, with its messages, artifacts, versions and journal events, and
every push configuration. Nothing expires or is pruned on a schedule, so a
long-lived context grows with every task in it. Deleting the context is what
removes all of it.

A deletion that cannot finish in one request - a cancellation still settling
on another server, a database error, a concurrent attempt at the same deletion
- answers `ContextDeletionInProgress` (`1001`, HTTP `409`, retryable, with a
`deletionOperationId`) and stays durable. The same caller repeating the
request resumes it, and a server resumes every pending deletion of its agent
in the background when it starts. A definitive refusal - a cancellation the
agent rejects, or framework state its executor cannot delete
(`AgentFrameworkExecutor.supports_state_deletion`, asked before any task is
cancelled) - returns the context to `active` without the caller's binding and
answers `ContextNotDeletable` (`1002`, HTTP `409`).

Nothing the deletion removed comes back. A new task in a context that is
`deleting` or `deleted` is refused when it would first be written - a message
admitted just before the deletion started included - with
`ConcurrentTaskModificationError`; in PostgreSQL that check holds the
reservation row, so it and the end of a deletion cannot interleave. A late
write of a removed task is refused too: in PostgreSQL its version row is gone,
so the write is stale, and as a new task it is refused by the check above; in
memory the task is remembered as retired. A stream still open on a
task cancelled by the deletion closes with the outcome the task declared,
since the task itself is no longer stored.

Limitations, as implemented:

- A `blocked` context (from before reservations) has no holder to key its
  framework state by: its tasks are deleted, its framework state is not, and
  the context stays closed to every caller.
- A framework state store outside the SDK's own backends is deleted only if
  the executor can do it; with a LangGraph checkpointer without
  `adelete_thread`, removing a context's last binding answers
  `ContextNotDeletable`.
- Unattributed invocations are never bound, so their tasks in a shared
  conversation are deleted with it but listed and read by nobody.
- A removed participant of a shared gateway conversation is bound again by
  its next message into it, which is a new authorized message rather than a
  restored grant.

### `context=None` in the stores

The stores' `context` parameter keeps a2a-sdk's `TaskStore` signature.
`context=None` is deliberate unscoped access for Python code that holds the
store itself: `get`, `list`, the context listings, cancel and `delete` then
reach every owner's tasks of this agent.

A write never goes unowned. A task's owner is fixed by its first write, and
only a context names one:

| `save(task, context)` | New task | Existing task |
|---|---|---|
| a user's context | owned by the resolved user | saved if it is the recorded owner, else `TaskOwnerMismatchError` |
| `ServerCallContext()` | owned by the anonymous owner `""` | as above, with owner `""` |
| `None` | `TaskOwnerUndefinedError` - nothing is written | saved, keeping the recorded owner |

Context listings (`get_context_tasks`, `get_context_last_task`) are ordered by task creation, newest first, across owners;
an update keeps a task's place.

The owner here is the caller. Which server process executes a task plays no
part in who may see or cancel it.

## A2A methods: what a client sees

The standard A2A methods are a2a-sdk 1.4's, and Aion's handler adds to them
rather than replacing them. A client sees a2a-sdk's behaviour except where
this section says otherwise.

- **A message to a task that already has an outcome** is refused with
  `UnsupportedOperationError` (`-32004`), naming the state:
  `Task <id> is in terminal state: TASK_STATE_COMPLETED`.
- **`CancelTask`** answers with the task's outcome: `CANCELED`, or the
  outcome its running turn reached in the meantime. It activates none of the
  extensions named in `A2A-Extensions`, nor does `GetTask`. On a task that
  already has an outcome it answers `TaskNotCancelableError` (`-32002`); a
  missing task, or another caller's, answers `TaskNotFoundError` (`-32001`).
- **`SubscribeToTask`** on a task that already has an outcome answers
  `UnsupportedOperationError` (`-32004`), as in a2a-sdk; the result is read
  with `GetTask`.
- **An agent whose `capabilities.streaming` in `aion.yaml` is false** says
  so on its card, and `SendStreamingMessage` and `SubscribeToTask` are
  refused with `UnsupportedOperationError` (`-32004`), as in a2a-sdk; a
  `SendStreamingMessage` receives the refusal as the error event of the
  stream it opened. Push notifications, `SendMessage` and `GetTask` work as
  for any agent.
- **An error the server did not plan for** - the database refusing the
  connection, a bug - answers `-32603` with `Internal error` and the
  standard `google.rpc.ErrorInfo` detail (`reason` `INTERNAL_ERROR`),
  without the exception's text: no database address, SQL or parameters
  reach the client. This holds for every method, A2A 1.0 and 0.3 and the
  Context extension's, in a plain response and as the last event of a
  stream. The exception goes to the server log as an ERROR record with its
  traceback. A2A errors (`TaskNotFoundError` and the others) keep their
  text, and so does an `InternalError` raised with a message of its own.
- **`message/send`** always answers with a `Task`, never a bare `Message`,
  and every stream - `SendStreamingMessage` and `SubscribeToTask` alike -
  closes with the stored `Task`, where a2a-sdk may close one with the last
  status update.
- **`CreateTaskPushNotificationConfig`** answers with the config as stored: an
  `id` the request left empty is the task's id.
- **Params** fields a method does not define are ignored, for the standard
  methods and the Context extension's alike. A request whose params do not
  parse answers `-32602`; its `error.data` is a list holding a
  `google.rpc.ErrorInfo` detail (`reason` `INVALID_PARAMS`, `domain`
  `a2a-protocol.org`) with the reason in `metadata.parseError`.
- **The Context extension's methods** (`GetContexts`, `GetContext`,
  `DeleteContext`) check `A2A-Version` as the standard methods do: another
  major version than 1 answers `VersionNotSupportedError` (`-32009`). A call
  without the header is served, where a standard method reads it as 0.3 and
  refuses it. A response carries the Context extension's URI in
  `A2A-Extensions`.
- **`ListTasks`** page tokens are opaque cursors naming a position in the
  listing, so a token stays valid when the task it names changes or is
  deleted. A token that is not such a cursor answers `-32602`, and the
  PostgreSQL store also refuses one issued for different filters.
- **The agent card** carries a weak `ETag`; a request with a matching
  `If-None-Match` answers `304`.
- **The address in the agent card**, in both of its interfaces, is the
  agent's address behind the proxy when `AION_PUBLIC_URL` gives the proxy's
  public address: `<AION_PUBLIC_URL>/agents/<agent id>`, the id
  percent-encoded by `build_agent_path` (`aion.server.constants`), the
  builder the proxy's routes and the CLI use too. The variable always names
  the proxy, also for a server started without one; a value that is not an
  absolute `http` or `https` address, or that carries a query or a fragment,
  stops the server at startup. Without it the card gives the address the
  server listens on, `http://0.0.0.0:<port>`, which reaches the agent only
  from the same machine.
- **Push notifications** carry the config's `token` as
  `X-A2A-Notification-Token` and its `authentication` as `Authorization:
  <scheme> <credentials>`; credentials without a scheme are sent as
  `Bearer`.
- **Push notification URLs** on a server the Aion platform hosts
  (`DEPLOYMENT_ID` set) must be `http` or `https` and resolve to public
  addresses only: a config naming another one - loopback, private,
  link-local, the cloud metadata endpoint - is refused with `-32602`,
  created on its own or inline in `SendMessage`, and a delivery to a stored
  one is skipped. Elsewhere any URL is accepted.

### How a client receives a task's updates

A run belongs to the server, not to the request that started it: it goes on
when the client disconnects, and stores its outcome either way. A client
follows it through one of the methods below. The task stores everything the
run produces - status changes with their messages, artifacts (the streamed
answer and the agent's thoughts among them, see [The SDK's own
artifacts](#the-sdks-own-artifacts)), the outcome - so every method sees the
same task. A streamed section of the answer or of the thoughts is stored once
it ends: a stream of the server running the task and its push notifications
get each chunk as it comes, while a read of the task, and a subscriber on
another server, get the section once it has ended.

| Method | How it is delivered | What arrives | Connection held |
|---|---|---|---|
| `SendStreamingMessage` | SSE on the request, opened and closed by the stored `Task` | every event of the run | until the task has an outcome or waits for input |
| `SendMessage` | one JSON response: the `Task` once it has an outcome or waits for input; with `configuration.returnImmediately`, the task at once while the run goes on | the task | as for the stream; none with `returnImmediately` |
| push notifications | `configuration.taskPushNotificationConfig` on a send, or `CreateTaskPushNotificationConfig`; the server POSTs each event of the run to the webhook, an outcome or a wait for input as the full `Task` | every event of the run | none |
| `SubscribeToTask` | SSE: the stored task, then the live events until the task stops; a task that already has an outcome is refused | every event of the run; on another server read from the task's journal, a streamed section in one event once it ends | until the task stops |
| `GetTask` | one JSON response: the stored task, its history cut to `historyLength`; a streamed section still open is not in it | the task | none |

Push carries every outcome the task stores, including those the run did not
write itself: a cancel written by another server, the `FAILED` of an agent
that raised, a task settled at shutdown or as abandoned. Each event is
queued for every webhook of the task once the server has applied it to the
task, and a webhook
receives the task's events one at a time, in order, in the background: the
stream, the answers and a cancel do not wait for it, so a push can arrive
after the same change reached a stream or an answer. Each attempt waits up
to `PUSH_NOTIFICATION_TIMEOUT_SECONDS` (default 5 s) for the webhook. The
webhooks are the task's push configurations as the server read them at most
a second before: a configuration created or deleted through this server
counts at once, one created or deleted on another server within a second.
An outcome goes to the configurations the task has when it is pushed.

A delivery is acknowledged by a success status. A timeout, a connection
that failed, or HTTP 408, 429 or 5xx is tried again after 1, 2, 4, 8 and
16 s - six attempts in all; a `Retry-After` of the receiver replaces the
next pause, up to 16 s. A timed-out request may have reached the receiver,
so a webhook can receive an event twice. Any other refusal is not tried
again. A delivery that gives up is logged as a warning; the task keeps its
state, readable through `GetTask`. While a webhook keeps failing, an outcome
queued for it replaces the events waiting in front of it - the outcome is
the whole `Task` - and the event being tried keeps its attempts. A webhook
holds at most 1000 waiting events of a task; past that the oldest one that
is not an outcome is dropped. The queues live in the server process: what
they hold when it stops is not delivered.

A stream that closes on a `Task` that is still `SUBMITTED` or `WORKING`, and
a `SendMessage` answered with one, did not see the run end: a2a-sdk drops a
subscriber that falls 1024 events behind (it logs `Evicting event queue
sink`), and a stopping server closes its connections. Resubscribe with
`SubscribeToTask`, or poll `GetTask`, for the outcome.

### Several servers of one agent

With PostgreSQL the server runs a2a-sdk's cluster mode, so any number of
servers of one agent can share the database. The rules are a2a-sdk's:

- Any server executes any request it receives. Each task has a version in
  `task_versions`; every write names the version it was derived from, and a
  stale one is refused. The event of each write goes to `task_events` in the
  same transaction. The chunks of `aion:stream-delta` and
  `aion:thinking-delta` are not written one by one: a section is written when
  it ends - with its last chunk, or with the task's next write - and goes to
  the journal as one event: a section of the answer whole, starting the
  artifact over, a section of the thoughts as the thoughts it adds. A section
  still open when the task is cancelled on another server, or when the
  server running it dies, is not in the task; after such a cancel the server
  running the turn goes on streaming and pushing its chunks until it reads
  the cancel from the journal, within 0.5 s.
- A subscriber on a server that is not running the task is served the stored
  task and then the task's journal, polled every 0.5 s, until the task stops
  again. The server running a turn follows its task's journal the same way
  for as long as the turn runs, to learn that another server ended the task.
- The next turn of a paused task runs on whichever server receives it, from
  the stored task. Framework state has to be in the same database for that:
  the SDK's PostgreSQL checkpointer and session service are.
- A turn of another task in a context whose turn is running is refused with
  `context_busy` on any server: the turn is recorded in
  `context_reservations` (see [One turn at a time in a
  context](#one-turn-at-a-time-in-a-context)).
- Nothing stops two servers from executing one task at once - a second
  message into the running task sent to another server is executed there. The
  version decides what lands: a write over a task that another execution has
  already finished is dropped, and that execution stops. An executable
  extension's task is the exception by default: a message into its running
  task is refused with `task_busy` on any server, unless its executor
  queues one (`message_to_busy_task = "queue"`). An extension that runs one task
  per context - behavior evolution - rejects a second one with `context_busy`
  on any server too, because its check reads the database.
- A task routed to an executable extension is served by that extension only. A server
  without it - another image during a rollout - refuses a message into the
  task with `extension_unavailable` and leaves the task as it was.
- `CancelTask` for a task this server holds cancels it through its executor.
  For any other task it writes `CANCELED` over the stored version, sends its
  push notification and answers at once. The server executing the task sees
  the outcome in the task's journal within a poll interval and stops the turn
  as a cancel there would: its executor is asked to stop
  (`TaskExecutor.cancel`) and given 15 s, nothing the turn yields afterwards
  is written into the task, and a turn that does not end by then is torn
  down.
- A server that dies leaves its tasks in the state they had. Any server can
  cancel such a task, and any server settles it once it has gone without a
  durable write for longer than `AION_STALE_TASK_TIMEOUT` (seconds, default
  3600, `0` turns it off): `FAILED` with
  `aion:settledReason=task_abandoned`, and for an executable extension's
  task the error `task_abandoned` (retryable) as the extension's failure
  carries it. Every
  server runs the sweep, one at a time per agent under a lock, every 60
  seconds or every half of the timeout when that is shorter, and a message
  into such a task settles it first. A server never
  settles a task whose turn runs in its own process - it logs a WARNING for
  one its sweep finds - and never a task waiting for input. The write is
  versioned: a task written in the meantime keeps its state, and a turn
  still running somewhere is stopped as after a remote cancel. Keep the
  timeout above the longest a turn of the agent goes without writing a status
  or an artifact; a section of the streamed answer or of the thoughts is
  written when it ends, not with each chunk.
- An orderly shutdown stops accepting requests, then asks every turn it runs
  to stop (`TaskExecutor.cancel`) and waits together for the ones whose
  executor can stop them: the server closes such a turn's task `FAILED` with
  `server_shutdown`, and a stream open on it receives that outcome. uvicorn then waits for the
  connections still open, so a stream on any other task does not hold the
  shutdown, and the tasks the server was still running are settled as
  `FAILED` with `aion:settledReason=server_shutdown` and pushed; the push
  queues get what is left of the settlement's share, and what they have
  not delivered by then is given up. `AION_SHUTDOWN_TIMEOUT`
  (seconds, default 25) bounds all of it: `aion serve` kills an agent that
  has not stopped by then, and the agent divides it among the steps
  (`aion.server.shutdown`) - by default 15 s for the running turns, which
  `TaskExecutor.cancel` receives as `within`, 5 s for open connections, 2 s for
  the settlement and 3 s for the rest. Set it a few seconds below the stop
  timeout of the platform running the server - Kubernetes
  `terminationGracePeriodSeconds`, `docker stop -t` - so the server's own
  shutdown finishes first.
- The journal keeps the events of every write of a task for as long as the
  task exists. Deleting the task, or its context, removes its events in the
  same transaction as the task.

Without a database the store is in memory and the server is a2a-sdk's single
process: no versions, no journal, nothing shared, so one server only.

## Callback execution scope

The executor builds callback attribution from the current accepted request, not
from saved task history. An activated usage-attribution carrier stays opaque and
is forwarded unchanged. Without a carrier, callbacks send only their normal
service credentials. Aion assigns the deployment's daemon to agent, originator,
and executor, with the deployment organization as payer. Incoming authentication
and task ownership remain independent of usage attribution.

The ContextVar scope covers stream consumption, resume and cancellation, then
restores its parent even on failure. Async work spawned inside it inherits that
invocation's scope. Work transferred to another process must establish a fresh
execution scope; never checkpoint a bearer or restore attribution from framework
state. A supplied-but-unactivated or invalid usage carrier is an error, not a
signal to fall back to deployment attribution.

## Response Extension Provenance

A2A 1.0 JSON-RPC responses acknowledge verified invocation extensions in the
`A2A-Extensions` header, including empty or delayed streams. Unknown declarations
are not acknowledgment. Runtime-produced agent messages retain the same URI list
through persistence; earlier history and user messages are not relabeled. This
does not require copying extension payloads into response metadata. The A2A
methods are served over JSON-RPC only; the Context extension adds its own
HTTP+JSON routes (see [Contexts](#contexts)).

### The SDK's own artifacts

Messages are how the agent talks to the user; artifacts are what a task
produced. The SDK fills four artifacts under reserved ids itself, one of
each per task, and stores them like any other - the stream, the task record
and push subscribers all get them:

- `aion:stream-delta` is the answer the model streamed. A section's chunks
  arrive with `append` set (the first without it, which starts the artifact
  over) and are delivered as the agent produced them. The section ends with
  `lastChunk` set: on its last chunk when the framework marks it, or else on
  an empty chunk after it; the text is never sent again. With PostgreSQL the
  task stores the section once it ends, not each chunk (see [Several servers
  of one agent](#several-servers-of-one-agent)); the in-memory store stores
  each chunk. When the task stops (`COMPLETED`, `INPUT_REQUIRED`, `FAILED`,
  `CANCELED`), the task manager joins the text it holds into one part
  (`join_streamed_answer`), which the closing Task, `GetTask` and
  `GetContext` with `includeArtifacts: true` return. A later section of the task replaces the earlier
  one. A LangGraph node's graph-state messages write records its new assistant parts
  together under one SDK-assigned A2A message ID. A section `Thread.reply`
  streams to a distribution carries its routing target as one more part on
  its first chunk, and the target stays beside the joined text.

  The streamed text has reached the client as it was streamed, and the
  section keeps it. The task's history holds the reply as the agent keeps
  it, recorded without being sent again: a LangGraph node's message as the
  graph keeps it, and an ADK response as the session keeps it - the event
  ADK keeps after the chunks, with any change an `after_model_callback`
  made. A file or data part of that ADK response did not stream: it goes
  to the client as a message, which the recorded reply completes under the
  same ID. An agent that must not show a text to the client changes it
  before it is streamed. An agent whose `capabilities.streaming` in `aion.yaml` is
  false does not stream: each section reaches the task and push
  subscribers as one chunk once it has ended (`whole_sections`).
- `aion:thinking-delta` holds the agent's thoughts, which only its own code
  sends (`emit_thinking`, `Thread.thinking`): one text part per thought, for
  the whole task. The pipeline makes the task's first thought create the
  artifact and every later one extend it. A thought never ends its section:
  with PostgreSQL the thoughts are stored with the task's next write - a
  status, another artifact, the end of a section of the answer.
- `aion:reaction` is the agent's latest reaction to a message.
- `aion:assistant-answer` is given to a task that completes having produced
  no result in any of its turns - no artifact but its thoughts
  (`aion:thinking-delta`) and reactions (`aion:reaction`), which are not
  results (`is_result_artifact`): the content of the last message
  the agent sent in the completing turn, without the message's routing
  target, and that message's id in `aion:sourceMessageId`. A completed task
  without such a message gets none, and the server logs a warning. A failed
  or cancelled task never gets an automatic answer. If the agent emits an
  explicit Assistant Answer, the server preserves it and does not create
  another from message text. Its parts supply the answer. The optional
  `aion:sourceMessageId` associates it with a message so clients can avoid
  duplicate content.

Any other artifact is a result of the task, and so is `aion:stream-delta`;
the thoughts, the reaction and the copied answer are not. An artifact the
agent sends somewhere in particular carries its routing target the way a
message does: a `MessageActionPayload` data part beside its content, and the
messaging extension in its `extensions`.


## Server and background logging

Applications use ordinary Python loggers. The server's root handlers write to
its console and, when `LOGSTASH_HOST` and `LOGSTASH_PORT` are configured, to
Logstash. `LOG_LEVEL` defaults to `INFO`; Logstash excludes debug records and
records without a running version, invocation distribution, or trace.

The model clients' loggers (`LiteLLM`, `LiteLLM Proxy`, `LiteLLM Router` and
`openai`) are held at `WARNING` whatever `LOG_LEVEL` says: below it they print
every model request whole, the conversation, its files as base64 and the
attribution token. So are the HTTP client's (`httpx`, `httpcore`): at `INFO`
they print every request's full URL, a stored file's download link with its
grant among them, and a handler the agent adds itself would print it. Every
file the server stores is logged once at `INFO` -
whose it is (`inbound` or `agent`), its name, type and size, the file and
version the storage service gave it, and the task and context - without its
link, which carries its own access. A file downloaded because it was not in
memory is logged at `DEBUG`, naming the host only.

The proxy stays silent for HTTP 200 responses to `/health/` and `/health/system/`.
Other requests are logged at debug level, or warning for proxy-owned failures,
with the method, path, status, client address, and supplied `Host`, `User-Agent`,
`X-Forwarded-For`, and `X-Real-IP` headers.

`VERSION_ID` identifies startup, shutdown, scheduled jobs, and background threads
without requiring an incoming request. Within a request, its version and tracing
context take precedence. Logs emitted before a version is supplied or resolved
remain on the console unless another accepted identity is present; they are not
buffered for later attribution. Ordinary library and root log records receive
the same optional context fields as Aion records.

The agent process logs `Agent server starting` after configuring its handlers.
`Agent server ready; accepting requests` follows completed application startup
and socket binding. A failed lifespan emits a failure event instead. These events
use the SDK logger, independently of the suppressed Uvicorn INFO messages.

Each `aion serve` launch opens an `application.startup` trace before loading
the application. Its agent processes use `agent.startup` child spans and its
proxy uses `proxy.startup`. Process launches carry W3C trace context explicitly;
each child keeps the trace ID and generates its own span ID. Log records expose
`trace.id`, `span.id`, `span.name`, and `parent.span.id`, together with the
existing deployment, organization, version, host, and process identifiers.
Database preparation, plugin initialization, agent construction, application
assembly, and lifespan startup have their own phase spans. Awaited operations
and migration work dispatched with `asyncio.to_thread` retain that context.

Readiness is acknowledged after lifespan initialization and socket binding.
Startup spans finish at readiness or failure; the launcher records a failed
startup if any required child fails.

A failed startup is logged once, by the span that ends it:
`agent.startup failed: <reason>`. A `ConfigurationError` is logged without a
traceback, since its message says what to change: an unreachable
`POSTGRES_URL` (`DatabaseUnavailableError`, with the driver's reason), a
database behind its migrations, a user without the rights to migrate, wrong
authentication or file storage settings, an agent `path` that names nothing.
An `AgentCodeError`, raised when the agent's module fails while it is
imported, is logged with the traceback of the module's own exception; any
other exception with its own. The agent process sends the reason to the
launcher, and `aion serve` ends with `Agent '<id>' did not start: <reason>`. With `--startup-timeout 0`, the launcher
records `application.startup launched`, without claiming readiness, while each
child still records its own eventual outcome. A later managed-process restart
captures fresh launch context instead of replaying the original carrier: when
the proxy dies while agents still serve, the launcher starts it again on its
reserved port, and the new proxy opens its own `proxy.startup` trace.

Each HTTP request runs in the span
`aion.server.core.middlewares.tracing.dispatch_request`, which continues the
platform's trace when the request carries one (the Traceability extension).
An A2A method runs in a span a2a-sdk's `OpenTelemetryPlugin` opens inside it,
named after the method (`SendMessage`, `GetTask`, ...) and carrying the task
and context ids, and an agent turn runs in
`aion.server.agent.execution.request_executor.execute` inside that. A log
record names the span it was written in, so a request's lines read as the
request's own, the method's, and the agent turn's.

Requests, the platform connection, and ongoing background maintenance do not
inherit startup tracing. An error that stops `aion serve` after its startup
finished is logged outside the startup trace, not as a failed start. Database pool workers start without tracing context;
the awaited pool readiness check retains the initialization span. Agent and
proxy lifespan failures log their cause before leaving their startup span.
Code that launches long-lived background tasks during
initialization should also detach the startup context for those tasks; ending
a span alone does not clear the context a task inherited. Tracing initialization
preserves an application-configured OpenTelemetry provider. The SDK supplies
log correlation by default; it does not configure a span exporter or connect
startup to the backend deployment trace.

An independently launched child process must configure its own logging or relay
structured records to its parent. Environment inheritance alone does not carry
Python handlers into that process. Raw subprocess stderr is not a log protocol.

### Local multi-agent forwarding

The local proxy streams uploads on demand and relays response bytes without
decoding compressed content. HTTPX owns upstream framing. Route paths are
encoded separately from the original query. Each response releases its
upstream connection when the consumer finishes or disconnects. If the
agent connection fails after headers, the proxy interrupts the transfer
so clients can detect a truncated download.

### Public agent links

The lifespan of each agent process binds its own agent key for
`aion.core.runtime.public_url`. A first call lazily requests addresses
with Version credentials. Concurrent callers share one lookup for the
preview, interactive proxy and direct addresses. Available bases expire after
one minute. A missing address is retried on the next request for that
address. Local servers can start without credentials.
Shutdown clears the binding and cancels pending discovery.

### Signed usage during tool selection

The first nearest lookup in a turn verifies the forwarded usage JWT against
the invocation key source and the presenting Version. A verified HTTP callback
also has to match the admitted deployment. Only the signed execution principal
selects Behavior tools. The receiving environment can separate locations.
Usage cannot authenticate an incoming request. Each callback still sends
the original attribution and Aion rechecks permissions.
