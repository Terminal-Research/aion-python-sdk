# Changelog

## [0.2.3](https://github.com/Terminal-Research/aion-python-sdk/compare/v0.2.2...v0.2.3) (2026-12-10)

### ⚠ BREAKING CHANGES

* **adk:** a conversation through Aion's gateway that an ADK agent keeps in PostgreSQL starts a new session after the upgrade: the agent does not see the turns before it, a reply to a task of it that waits for input runs as a new turn, `user:` state no longer reaches the agent's other gateway conversations, and the memory kept for a conversation whose context ID is longer than 41 characters is not found. Conversations outside the gateway keep their sessions, their `user:` data and their memory
* **cli:** `aion serve` serves only when every agent of `aion.yaml` started: an agent that does not start ends the command with its reason, where the other agents used to serve without it
* **mcp:** remove `aion.mcp.load_proxy` and the `aion.mcp` section of `aion.yaml`: `aion serve` never mounted the proxy. The server extras no longer install `asgi-proxy-lib`. MCP endpoints of Aion servers are unchanged
* **authoring:** use `aion_runtime_context_mcp_endpoints` outside the server to forward an explicit context. MCP connection configs omit the endpoint snapshot’s usage attribution and trace ([d33a3284](https://github.com/Terminal-Research/aion-python-sdk/commit/d33a3284faa6a15f7932861ce2e9b13fb444ab99))
* **core:** supply usage attribution per request. Model and MCP clients reject a fixed carrier that the current request does not confirm ([f7aaab8b](https://github.com/Terminal-Research/aion-python-sdk/commit/f7aaab8b38918e95a869cf6279a03a185bd6858f))
* **core:** pass `base_url` to model request hooks for a custom service origin. Requests to other origins lose authorization, attribution and trace headers ([f7aaab8b](https://github.com/Terminal-Research/aion-python-sdk/commit/f7aaab8b38918e95a869cf6279a03a185bd6858f))
* **core:** use `async_openai_kwargs()` for `AsyncOpenAI` and `openai_kwargs()` for `OpenAI`. Pass a custom `http_client` to the matching helper ([f586b92a](https://github.com/Terminal-Research/aion-python-sdk/commit/f586b92a9180b70a2fe3107e48e9361b89ba0acc))
* **files:** handle attachment preparation errors and model refusals in the caller. Both adapters propagate the error on the complete request.

### Features

* **core:** expose optional `mention` and `direct` flags on incoming message events

* **server:** give clients the agent's address behind the proxy in its agent card when `AION_PUBLIC_URL` names the proxy's public address: `<AION_PUBLIC_URL>/agents/<agent id>`, the id percent-encoded, as in every agent path the proxy and the CLI give. Without it the card keeps the address the server listens on

* **cli:** restart an agent that stops while `aion serve` serves, on the same port, after a pause that doubles from 1 s up to 60 s; requests that reach it meanwhile wait for the new process. `aion serve` no longer exits when every agent has stopped

* **core:** open speech and video links as single-pass streams with shared HTTP errors

* **core:** poll a video by receipt or URL with optional bounded waiting

* **core:** build video frames and references from file IDs and conversation images

* **core:** type video rates, routing preferences and completed clips

* **core:** submit and track video generations and stream protected or shared media downloads

* **core:** request speech download links and handle direct audio in the same call

* **core:** read the remaining bytes of a sync or async speech response

* **core:** select whole or streaming chat and Responses results with the native client

* **adk:** normalize inline recordings for audio-capable chat models

* **langgraph:** send canonical audio formats in chat messages

* **files:** transcribe conversation recordings and report versioned file errors

* **core:** build chat audio parts from recording bytes and MIME types

* **core:** attach current attribution to sync and async OpenAI clients at send time

* **core:** validate agent registration documents with the generated GraphQL client
* **core:** expose the allowed caller types for each SDK GraphQL operation

* **files:** set the lifetime of a public link from `create_read_grant` in seconds with `ttl_seconds`; `ttl_minutes` still works, and only one of them can be given. Without a lifetime the link lasts until it is revoked. Links in agent replies last one hour.

* **cli:** sign in from the shell with `aion chat login`, optionally to another environment with `--env`; it shares the login of `/login` inside `aion chat`

* **cli:** put the command that fixes a problem on its own indented line in every hint of `aion` and its chat: sign-in and workspace hints, `aion db check`, `aion validate` and the missing extras

* **cli:** name the environment by its address in `aion chat login`, and always print the link to the sign-in page and to the Aion app

* **cli:** attach a file to `aion chat run` with `--file <path>`, repeatable; the files follow the message text

* **cli:** check the agents of `aion.yaml` before a deployment with `aion validate`: what `aion serve` would refuse, then whether the platform would register them; `--local` checks the file only, `--json` prints the issues ([#262](https://github.com/Terminal-Research/aion-python-sdk/pull/262))

* **server:** start with an `aion.yaml` that has keys this SDK version does not support: they are ignored and listed in one warning, `Unsupported keys in aion.yaml (ignored by aionto-sdk <version>)`. A wrong value or a missing required key still stops the start, listed under `Invalid keys in aion.yaml` with each key's path, such as `aion.agents.echo.version`. `aion validate` prints both lists and reports the unsupported keys in `warnings` of `--json`; they do not fail the check

* **models:** stream synthesized speech with its media type and close the response on early exit

* **models:** transcribe a WAV or MP3 upload or a versioned Aion file, with optional word and segment timings

* **models:** discover transcription and synthesis models, provider formats, and voice IDs

### Bug Fixes

* **server:** write a streamed answer and the agent's thoughts to PostgreSQL once per section instead of once per chunk, and read a task's push configurations at most once a second, but afresh for its outcome: every chunk cost a transaction that wrote the whole artifact again. Clients and push receivers still get every chunk; `GetTask`, and a subscriber on another server, see a section once it ends. When another server cancels a task or settles it as abandoned, the server running its turn learns of it within 0.5 s and streams the answer until then, so a webhook can get a few chunks after the cancelled `Task`

* **cli:** report pending runtime health checks at startup and warn if registration takes a minute

* **adk:** keep the `user:` state and `user:` artifacts of a conversation through Aion's gateway to that conversation, as its memory already was: every conversation of an agent in one environment, with one user or a group, shared them, so a turn read what the agent kept in another user's conversation. A private caller's `user:` data is still theirs in all of their conversations. A gateway conversation that began on an earlier release starts a new ADK session: its earlier session and the shared `user:` state are not read
* **proxy:** cancel the request to an agent when its client disconnects before the agent answers: an abandoned request to a hung or dead agent held its connection to the agent, and 100 of them made every other agent behind the proxy answer `504` after 30 s
* **proxy:** do not limit the number of connections to the agents: 100 open streams to one agent made a request to any other agent wait 30 s and answer `504`
* **langgraph:** with langchain 1.7, keep langchain's deprecation warning for `internal_call_metadata()` out of the output of every `aion` command and of the server: the server read the token that marks a middleware's own model call through that helper as it was imported
* **adk:** run a synchronous function tool in ADK's tool thread pool (four threads) with google-adk 2.11 and later: it ran on the server's event loop and held up every other conversation of the process until it returned, and the messages it sent with `emit_*` reached the client only after it. The synchronous tools of one model response run at the same time, so they must be thread-safe
* **server:** answer an unexpected server error with a bare `Internal error` (`-32603`) in every A2A method, 1.0 and 0.3, in a plain response and in a stream; the exception's text, with the database's address and user, the SQL statement and its parameters, reached the client. The exception is logged with its traceback
* **server:** take a conversation that became free while a message was being admitted: a message sent as a turn ended or was cancelled on another server got `context_busy` with no task named
* **server:** report why `aion serve` did not start in one log line, and end the command with it: `Agent '<id>' did not start: <reason>`. A setting to change is reported without a traceback: an unreachable `POSTGRES_URL` with the driver's reason (a refused connection, a rejected password, a missing database), a database behind its migrations, a database user that may not create the SDK's schema, wrong authentication or file storage settings, an agent `path` that names nothing. An agent module that fails while it is imported shows its own traceback once. These failures printed the SDK's tracebacks, some twice, and the command ended with `No agent started; the errors above say why`
* **cli:** report an invalid environment variable in one error line that names it and leaves its value out; the command printed a traceback
* **server:** free a conversation a minute after a turn that asked the user a question failed to release it, as when the server stopped first; other participants' messages got `context_busy` until the task's author answered or cancelled it
* **server:** report a YAML syntax error in `aion.yaml` by line and column, without repeating the file's path in every position
* **cli:** attach only a file marked with `#` in `aion chat` and `aion chat run`, as in `#./app.py`, which the `#` file picker now inserts; a path without `#` is sent as text. A marked file that is missing, a folder, larger than 512 KB or binary stops the message with its reason. Any path to an existing file was attached, `.env` included, and the path of a file too large or binary vanished from the text
* **cli:** print the error of an `aion chat run` that fails before it reaches an agent; the command printed `sonic boom is not ready yet` instead
* **cli:** exit with an error that names `aion chat run` when `aion chat` has no terminal, as in a pipe or a script; the chat printed an Ink error and exited with 0
* **cli:** print A2A JSON in `aion chat run --response-mode a2a`: a `SendMessageResponse` for a send and a `StreamResponse` per stream event, with proto JSON names such as `"state":"TASK_STATE_FAILED"` and `"parts":[{"text":…}]`; it printed the JS client's objects, with numeric enums and `$case` wrappers
* **cli:** exit `aion chat run` with a code that says how the agent's task ended: 0 completed, 1 failed, rejected, canceled or cut off before a final state, with a stderr line that names the task, 3 waiting for input or a sign-in; it exited with 0 whatever the task did
* **cli:** exit with 2 on a wrong command line in `aion chat run` and the other commands of the Node client, with the reason and the command that prints the usage on stderr and nothing on stdout; they exited with 1 and printed the general help on stdout
* **cli:** show the help with `-h` in `aion` and in every command; `aion -h` answered `No such option '-h'`
* **cli:** end `aion logs` without `AION_CLIENT_ID` and `AION_CLIENT_SECRET` with one error line that names them; the command printed a traceback
* **cli:** say on stderr since when `aion logs` waits and how to stop it; the command printed nothing until a log event arrived
* **cli:** name the cause when `aion chat`, `aion workspace`, `aion files` or `aion skills` cannot start the Node client: no `node` on `PATH`, or a `node` older than 22, with its version. The commands asked to build the client with `npm run prepare:python`, `aion skills` printed a traceback, and an older `node` failed inside the client
* **adk:** build an agent's ADK `Runner` when the server loads the agent: the `App`'s plugins are closed when the server stops even if it served no turn, and an `App` ADK refuses to run, such as one with two plugins of one name, fails the agent's load. The plugins of a server that served no turn were never closed, and such an `App` failed every turn
* **langgraph:** call the handler of `create_event_router` that was passed for the event's kind even when another handler has the same function name, as closures made by one factory or lambdas do; the last of them answered every such event. A `functools.partial` or an object with `__call__`, sync or async, is accepted as a handler; it failed the graph's build
* **langgraph:** stream an answer of an OpenAI model on the Responses API as the model produces it, and send it once; the client got the whole answer as a message when the call ended, then the same answer as a stream with an empty chunk in it. A text block without text produces no part
* **langgraph:** send an OpenAI model's refusal as text: the refusal block of the Responses API, and the `refusal` of a Chat Completions answer that is not streamed. A refusal of a `with_structured_output(...)` call fails the task with the reason `The model refused to answer: <refusal>`. The Responses refusal went out as a data part, the Chat Completions one was lost, and the structured-output refusal failed the task with the reason of an unexpected error
* **authoring:** use invocation-scoped MCP sessions when a transport cannot safely reuse credentials
* **mcp:** connect to Aion MCP servers with `langchain-mcp-adapters` 0.1.11 to 0.1.14: `load_aion_mcp_tools`, `aion_langgraph_mcp_client` and a `MultiServerMCPClient` built from `as_langchain_config()` failed on every connection with `Unsupported transport: http`. For those releases the config names the transport `streamable_http`; from 0.2.0 on it stays `http`
* **core:** validate usage attribution and caller headers on model and MCP requests
* **core:** align MCP trace metadata with HTTP overrides and omit ambient baggage
* **server:** preserve the A2A parent sampling decision and trace state on agent turns
* **langgraph:** preserve deferred initialization and cleanup on persistent MCP sessions
* **adk:** reuse MCP sessions across token refreshes and explicit trace changes
* **core:** keep MCP notifications and stream resumptions separate from session maintenance
* **core:** isolate MCP session credentials during nested tool discovery
* **core:** resolve credentials, usage attribution and trace context per call on reused MCP clients and sessions
* **core:** continue the active trace on model service and MCP gateway requests
* **core:** accept fractional progress in video job status
* **server:** select the configured PostgreSQL schema through Supabase's session pooler
* **core:** forward explicit speech streaming requests and preserve provider throttling errors
* **core:** allow longer pauses in signed media streams and support per-download timeouts
* **core:** preserve media download errors and let callers handle retryable conflicts
* **core:** redact signed media links from download errors and HTTP request logs
* **authoring:** accept mixed-case ADK and whitespace-padded LangGraph audio media types
* **langgraph:** propagate Aion callback failures once when model retries are enabled
* **core:** preserve the original callback error for compressed Model Service responses
* **core:** surface callback configuration errors once on older OpenAI clients
* **files:** preserve file service size errors and keep attachment details private in failed tasks
* **files:** retain the conversation media type in model file errors
* **server:** verify the tokens of a new Aion signing key without a restart: a request whose key is not loaded waits for a fresh fetch of the key set and is verified with it, and a key Aion no longer publishes stops verifying. Only a token that could be valid - a `kid` in thumbprint form, this server's `iss` and `aud`, an `exp` that has not passed - causes a fetch, at most one every 5 seconds. After Aion changed its key, every request was refused with `401` "the bearer token is signed with an unknown key" until the server restarted

### Documentation

* **cli:** name every command that needs Node.js 22 in the README's prerequisites: `aion chat`, `aion workspace`, `aion files` and `aion skills`; it named `aion chat` only

### Code Refactoring

* **proxy:** run the proxy's logging and Swagger middlewares as plain ASGI, which takes about 0.4 ms off each proxied request and passes large bodies through faster

### Miscellaneous Chores

* **server:** run on a2a-sdk 1.4.1, pinned exactly: a task whose start is cancelled, such as by a client that disconnects meanwhile, no longer leaves its `ActiveTask` behind

### Documentation

* **cli:** describe database setup through `aion db migrate` and `aion db check`

## [0.2.2](https://github.com/Terminal-Research/aion-python-sdk/compare/v0.2.1...v0.2.2) (2026-12-08)

### ⚠ BREAKING CHANGES

* **cli:** remove `aion db strip-request-metadata`. Run on its own, it found no request metadata keys and changed nothing; a server does not write request metadata into stored tasks
* **contexts:** GetContext returns whole tasks. Use pageSize, pageToken and includeArtifacts to load a conversation.
* **cli:** use the GraphQL catalog for skill installs, install reports and file upload choices
* **core:** catch `AionAuthenticationError` when `get_token()` or `get_token_sync()` cannot obtain an access token
* **cli:** remove `--workspace` from chat, run, and skills commands. They use the active login or the workspace that issued the skills API key

### Features

* **db:** `POSTGRES_SCHEMA_PREFIX` puts a deployment's schemas behind a prefix of its own (`support` gives `support_aion`, `support_aion_langgraph`, `support_aion_adk`), so deployments that share a database keep their own tables and database users; the servers and every `aion db` command use them, without `aion.yaml`. A schema is created only when missing, and a missing schema the user cannot create fails with the `CREATE SCHEMA ... AUTHORIZATION ...` that fixes it. Each schema is migrated under a lock of its own, so deployments migrate side by side. Without the variable nothing changes
* **langgraph:** load Aion MCP tools through `langchain.mcp` when the project holds mcp 2, where `langchain-mcp-adapters` cannot import; an MCP import failure names its cause and what to install ([#248](https://github.com/Terminal-Research/aion-python-sdk/pull/248))
* **server:** trace each A2A method with a2a-sdk's `OpenTelemetryPlugin`: a request's span holds a span named after the method (`SendMessage`, `GetTask`, ...) with the task and context ids, and an agent turn's span sits inside it. a2a-sdk's deprecated spans of its internal methods are no longer opened, so a log line written while a2a-sdk handles a request names the A2A method instead, and `OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false` no longer turns the request's and the turn's spans off ([#238](https://github.com/Terminal-Research/aion-python-sdk/pull/238))
* **server:** `capabilities.streaming` of an agent in `aion.yaml`, true by default: with false the card says the agent does not stream, `SendStreamingMessage` and `SubscribeToTask` are refused, the model answers whole (ADK `StreamingMode.NONE`, LangGraph without the `messages` stream mode, a node's reply sent when the node writes it to `messages`), and each section of `aion:stream-delta` reaches the task and push subscribers as one chunk ([#239](https://github.com/Terminal-Research/aion-python-sdk/pull/239))
* **cli:** install and update Google Antigravity skills with `--agent antigravity` in project or user scope
* **cli:** upload a file to the active workspace or an agent identity with `aion files upload` and `aio files upload`
* **cli:** choose a writable same-name file to replace, or keep both copies, when uploading
* **files:** accept workspace-relative filenames for direct and prepared artifact uploads
* **cli:** list workspaces and switch the active login by name or UUID with `aion workspace`, `aio workspace`, or `/workspace` in chat

### Bug Fixes

* **langgraph:** answer with what a Functional API `@entrypoint` returns, by the rule of an ADK `Workflow`'s output: text or an `AIMessage` is the reply, a dict of state keys is read as a node's write, `None` adds nothing, and any other value is the `structured_response` artifact. A reply a model streamed in a `@task` is written to the task's history without being sent again. The task completed without an answer, and a returned `AIMessage` reached the client only when the agent streamed
* **adk:** send the answer an `on_model_error_callback` gives in place of a model call that failed mid-stream as a message, and leave the call's section without an end mark; the section ended as a finished answer, and the answer reached only the task's history ([#250](https://github.com/Terminal-Research/aion-python-sdk/pull/250))
* **langgraph:** stream the answer of a model call a retry or a fallback makes again after it failed partway, in a section that replaces the unfinished one; it and every later stream reached the client only at the end of the turn ([#249](https://github.com/Terminal-Research/aion-python-sdk/pull/249))
* **server:** start a task from a message with an empty text part, such as a file sent with an empty caption; the task failed without a reason. A message that would start a task but is not the user's, or holds only empty text, is refused with `invalid_payload` and creates no task, and a failure while a turn is prepared fails its task with the reason that the agent stopped on an unexpected error ([#246](https://github.com/Terminal-Research/aion-python-sdk/pull/246))
* **adk:** fail a task that pauses on a long-running tool call on google-adk before 2.0, with a reason that names google-adk 2.0, and warn at startup about such tools; the reply reached the session but not the model, and the task completed without an answer ([#245](https://github.com/Terminal-Research/aion-python-sdk/pull/245))
* **adk:** keep a streamed reply in the task's history as ADK keeps it in its session, with any change an `after_model_callback` made after the chunks went out, as LangGraph keeps the replies nodes write to `messages`; the history held only the request ([#247](https://github.com/Terminal-Research/aion-python-sdk/pull/247))
* **langgraph:** leave out the model calls a langchain middleware makes for itself, which langchain marks with `internal_call_metadata()` from 1.3.15: the summary `SummarizationMiddleware` writes, the tools `LLMToolSelectorMiddleware` picks and the result `LLMToolEmulator` emulates streamed to the client as sections of their own before the answer ([#243](https://github.com/Terminal-Research/aion-python-sdk/pull/243))
* **langgraph:** answer a tool call an earlier turn left without a result with an error `ToolMessage` before the next turn; a turn cancelled while a tool ran or asked the user, or a tool that raised, made every later turn of the conversation fail ([#235](https://github.com/Terminal-Research/aion-python-sdk/pull/235))
* **adk:** answer a function call an earlier turn left without a response with an error response in the session before the next turn; a turn cancelled while a tool ran, or a tool that raised, made every later turn of the conversation fail on google-adk before 2.12 ([#235](https://github.com/Terminal-Research/aion-python-sdk/pull/235))
* **adk:** answer a long-running call with an error response before the next turn when the task waiting on it was cancelled or another turn of the conversation started meanwhile, as LangGraph answers a tool left waiting on `interrupt()`; a `LongRunningFunctionTool` or `request_input` left waiting made every later turn of the conversation fail, and a reply to such a task runs as a new turn ([#241](https://github.com/Terminal-Research/aion-python-sdk/pull/241))
* **adk:** leave the artifacts the SDK fills itself for every task out of ADK's artifact service: `tool_context.list_artifacts`, `load_artifact` and ADK's `load_artifacts` tool gave the streamed answer, the thoughts, the answer and the reaction as the agent's artifacts; `aion.core.agent.conversation.list_artifacts(include_sdk=True)` reads them ([#242](https://github.com/Terminal-Research/aion-python-sdk/pull/242))
* **server:** stop a turn within a poll interval of the journal (0.5 s) when another server cancels its task or settles it as abandoned, as a cancel on its own server does: its executor is asked to stop with the 15 s grace period and nothing it yields afterwards is written; the turn ran on until its next write before. Migration `012` adds an index on `task_events (task_id, seq)` for these polls
* **server:** answer one turn at a time in a conversation, on one server or many: a message that would start another task's turn while one runs in its context is refused with the retryable JSON-RPC error `context_busy`, which names the running task when it is the caller's own, and creates no task; a cancelled turn writes nothing more into the conversation's LangGraph thread or ADK session once another turn took it. Two turns of a context ran at once before, and one of them was lost from the conversation. Migration `012` adds the columns `turn_task_id` and `turn_taken_at` to `context_reservations`
* **langgraph:** request event streams for chat completions even when an agent supplies a JSON-only Accept header
* **core:** preserve the active request's executor for GraphQL skill installs and file upload lookups
* **cli:** renew a rejected sign-in and retry the request once in the same workspace
* **langgraph:** group the assistant messages in one node write into one ordered multipart A2A reply
* **langgraph:** keep streamed replies that nodes write to `messages` in task history
* **cli:** infer upload types from the local filename extension and accept an explicit `--media-type`
* **cli:** distinguish an upload still in progress from a retry with different contents
* **files:** fail model preparation on temporary token issuance failures so a retry includes the protected file
* **chat:** check the active login before sending to a hosted agent after a workspace switch in another terminal
* **files:** read sender-supplied bearer links within their turn and keep the grants out of task history
* **cli:** preserve a skill's release pin when another host uses the same installation directory

### Documentation

* **files:** document descriptions and tags in file list results

### Miscellaneous Chores

* **server:** run on a2a-sdk 1.4.0, pinned exactly: `ListTasks` gives each task as `GetTask` does, without its empty fields, and the A2A 0.3 `tasks/pushNotificationConfig/delete` answers with `"result": null` ([#237](https://github.com/Terminal-Research/aion-python-sdk/pull/237))
* **adk:** drop the `aion.adk_artifact_versions` table, unused since 0.2.1; a server of 0.2.0 cannot delete a context on a database this release migrated ([#234](https://github.com/Terminal-Research/aion-python-sdk/pull/234))

## [0.2.1](https://github.com/Terminal-Research/aion-python-sdk/compare/py-v0.2.0...v0.2.1) (2026-12-01)

### Features

* **adk:** run an ADK `Workflow` as the agent on google-adk 2.12 and later; a node's question pauses the task ([#209](https://github.com/Terminal-Research/aion-python-sdk/pull/209)) ([5b80549](https://github.com/Terminal-Research/aion-python-sdk/commit/5b80549bd615bb2c408d4cbffa717a1ebdc30d1f))
* **adk:** run an ADK `App` given as the agent with its plugins, events compaction and context cache; a path that names no object takes the module's `App` first ([#208](https://github.com/Terminal-Research/aion-python-sdk/pull/208)) ([f8fca9e](https://github.com/Terminal-Research/aion-python-sdk/commit/f8fca9e9dcafbc1009d49d7aa6db2b1e3f46c7d0))
* **adk:** give an agent a memory service in PostgreSQL: a user's later conversations find what it keeps, apart per agent and state owner, and per conversation through a gateway ([#205](https://github.com/Terminal-Research/aion-python-sdk/pull/205), [#214](https://github.com/Terminal-Research/aion-python-sdk/pull/214)) ([edceae5](https://github.com/Terminal-Research/aion-python-sdk/commit/edceae5a1e705fc36146677dcd40d47d3431aee7), [a0b7a74](https://github.com/Terminal-Research/aion-python-sdk/commit/a0b7a742ca8c9a0ca53e150e7370fab4aebd9825))
* **langgraph:** give a graph without a store of its own the server's, in PostgreSQL: memory across a user's conversations, apart per agent and state owner, and per conversation through a gateway ([#204](https://github.com/Terminal-Research/aion-python-sdk/pull/204), [#214](https://github.com/Terminal-Research/aion-python-sdk/pull/214)) ([9da72bd](https://github.com/Terminal-Research/aion-python-sdk/commit/9da72bdbc6211bc1c143ee5a5fbe37b16097ab0d), [a0b7a74](https://github.com/Terminal-Research/aion-python-sdk/commit/a0b7a742ca8c9a0ca53e150e7370fab4aebd9825))
* **langgraph:** say in the log at startup that a graph whose input has no `messages` field reads the message from the turn's context ([#203](https://github.com/Terminal-Research/aion-python-sdk/pull/203)) ([05913e0](https://github.com/Terminal-Research/aion-python-sdk/commit/05913e0682064615dc8bd2520526aa1f942f6454))
* **cli:** `aion db check` reports a framework's tables as one line, "LangGraph checkpoint and store tables" or "ADK tables", in place of "LangGraph checkpoint tables" and "ADK session tables" ([#204](https://github.com/Terminal-Research/aion-python-sdk/pull/204), [#205](https://github.com/Terminal-Research/aion-python-sdk/pull/205)) ([9da72bd](https://github.com/Terminal-Research/aion-python-sdk/commit/9da72bdbc6211bc1c143ee5a5fbe37b16097ab0d), [edceae5](https://github.com/Terminal-Research/aion-python-sdk/commit/edceae5a1e705fc36146677dcd40d47d3431aee7))
* **cli:** delete and move by word in `aion chat` as in the shell: Alt+Backspace and Ctrl+W, Alt+D, and Alt+Left/Right ([#229](https://github.com/Terminal-Research/aion-python-sdk/pull/229))
* **cli:** show under the composer of `aion chat` what Enter does with a command the menu does not list: run it, say how it is called, or say that there is no such command ([#229](https://github.com/Terminal-Research/aion-python-sdk/pull/229))
* **cli:** recall what was sent before in `aion chat` with Up and Down, each entry once; the latest 500 are kept in `~/.config/aion/chat-history.jsonl`, and `AION_CHAT_HISTORY=0` keeps none ([#229](https://github.com/Terminal-Research/aion-python-sdk/pull/229))
* **cli:** open the standalone terminal client with `aio chat` ([b7d751e](https://github.com/Terminal-Research/aion-python-sdk/commit/b7d751e89a16641eb66a2e4bd5471be440461c61))
* **cli:** install workspace skills with `aion skills` or `aio skills`: by name or ID, from a chosen publisher when names match, pinned to a release or updated ([7ec2151](https://github.com/Terminal-Research/aion-python-sdk/commit/7ec2151c624a20ff0f47254ed1df1e6048c2c9ff))

### Bug Fixes

* **a2a:** take an `aion:assistant-answer` without text - empty, blank or files only - as the answer in `answer_text` and `aion chat`, with no fallback to other text ([#210](https://github.com/Terminal-Research/aion-python-sdk/pull/210)) ([24dbc9a](https://github.com/Terminal-Research/aion-python-sdk/commit/24dbc9a43d6ef63f362d205c2b46c19b1ee41238))
* **adk:** close the agent's toolsets and its `App`'s plugins when the server stops ([#208](https://github.com/Terminal-Research/aion-python-sdk/pull/208)) ([f8fca9e](https://github.com/Terminal-Research/aion-python-sdk/commit/f8fca9e9dcafbc1009d49d7aa6db2b1e3f46c7d0))
* **adk:** ask the questions a run asks at once one at a time instead of completing the task after the first answer ([#209](https://github.com/Terminal-Research/aion-python-sdk/pull/209)) ([5b80549](https://github.com/Terminal-Research/aion-python-sdk/commit/5b80549bd615bb2c408d4cbffa717a1ebdc30d1f))
* **adk:** find the artifacts of a shared conversation's earlier turns with a database, whichever participant saved them ([#207](https://github.com/Terminal-Research/aion-python-sdk/pull/207)) ([cc62bc6](https://github.com/Terminal-Research/aion-python-sdk/commit/cc62bc61e288ea71e4f31f5e5afe15d7bd916222))
* **adk:** answer a reply only to a question of the task it is sent to; a question left by a cancelled task took the reply to a later task of the conversation ([#225](https://github.com/Terminal-Research/aion-python-sdk/pull/225))
* **adk:** let an `LlmAgent` use the tools of `aion_adk_mcp_toolset`; every turn that collected them failed ([#222](https://github.com/Terminal-Research/aion-python-sdk/pull/222))
* **adk:** install litellm below 1.106.3, as google-adk does: litellm 1.107.0 shipped a credential stealer, and the releases after it are not yet cleared ([#227](https://github.com/Terminal-Research/aion-python-sdk/pull/227))
* **config:** let an integer or float field of `aion.yaml` list numbers in `enum`, which kept the agent from starting; a value not of the field's type is refused ([#223](https://github.com/Terminal-Research/aion-python-sdk/pull/223))
* **files:** keep a stored file's download link out of the logs ([#201](https://github.com/Terminal-Research/aion-python-sdk/pull/201)) ([80ac9f6](https://github.com/Terminal-Research/aion-python-sdk/commit/80ac9f626152304271d710aafefc2b82143de9a1))
* **langgraph:** save a file as a link wherever the checkpoint keeps its message - in a model, a dataclass, a `Send` or an `interrupt()` - and in a checkpointer of the graph's own ([#202](https://github.com/Terminal-Research/aion-python-sdk/pull/202)) ([db12545](https://github.com/Terminal-Research/aion-python-sdk/commit/db12545e28b9d7b7ffb74d392e69b1752fdf644f))
* **cli:** keep newer skill installations intact during recovery, support symlinked host directories on first install, and finish bulk updates when a skill becomes unavailable ([461d7f3](https://github.com/Terminal-Research/aion-python-sdk/commit/461d7f36bdc7741661396d3b11c9661e23783143))
* **cli:** keep the conversations `aion chat` saves, and its session logs, readable by their owner alone ([#230](https://github.com/Terminal-Research/aion-python-sdk/pull/230))
* **cli:** keep `aion chat` from freezing and running out of memory after `/clear` or a change of workspace ([#219](https://github.com/Terminal-Research/aion-python-sdk/pull/219))
* **cli:** act on what was typed in `aion chat` when a key follows it at once: Enter right after `@agent` could neither switch the agent nor stop the reply still running ([#228](https://github.com/Terminal-Research/aion-python-sdk/pull/228))

### Documentation

* **langgraph:** read the user's text with `.text` in the README's example: a message's `.content` is a list of content blocks, which the example echoed back ([#224](https://github.com/Terminal-Research/aion-python-sdk/pull/224))
* **adk:** say that a `LongRunningFunctionTool` pauses a run only when its function returns `None` ([15db21f](https://github.com/Terminal-Research/aion-python-sdk/commit/15db21f7a8218e7fc57521ea465492bd17a050da))
* **files:** say that a stored part keeps the file's protected address, and its download link is issued on behalf of the caller ([15db21f](https://github.com/Terminal-Research/aion-python-sdk/commit/15db21f7a8218e7fc57521ea465492bd17a050da))

### Code Refactoring

* **adk:** keep the version numbers ADK's artifact service gives in the `aion_adk` schema, beside the ADK sessions; the table in the `aion` schema is no longer used ([#206](https://github.com/Terminal-Research/aion-python-sdk/pull/206)) ([c18efbf](https://github.com/Terminal-Research/aion-python-sdk/commit/c18efbfb80ed0964b62b9f7932cec85c69b335b4))

### Miscellaneous Chores

* release `@terminal-research/aion` to npm with every release, under the same version; its changes are listed in `libs/aion-chat-ui/CHANGELOG.md` ([#215](https://github.com/Terminal-Research/aion-python-sdk/pull/215)) ([34376af](https://github.com/Terminal-Research/aion-python-sdk/commit/34376afcdd0507543446dc40a99fbf9a7558b9b2))
* tag a release `v<version>`, one tag for both packages; releases up to 0.2.0 are tagged `py-v<version>` ([#215](https://github.com/Terminal-Research/aion-python-sdk/pull/215)) ([34376af](https://github.com/Terminal-Research/aion-python-sdk/commit/34376afcdd0507543446dc40a99fbf9a7558b9b2))
* name a final release's sections of both changelogs in `make release-prepare` ([#215](https://github.com/Terminal-Research/aion-python-sdk/pull/215)) ([34376af](https://github.com/Terminal-Research/aion-python-sdk/commit/34376afcdd0507543446dc40a99fbf9a7558b9b2))
* write a GitHub Release's notes from the release's sections of both changelogs ([#215](https://github.com/Terminal-Research/aion-python-sdk/pull/215)) ([34376af](https://github.com/Terminal-Research/aion-python-sdk/commit/34376afcdd0507543446dc40a99fbf9a7558b9b2))
* check the `aio` CLI's tests, bundle, package and version on every pull request ([#215](https://github.com/Terminal-Research/aion-python-sdk/pull/215)) ([34376af](https://github.com/Terminal-Research/aion-python-sdk/commit/34376afcdd0507543446dc40a99fbf9a7558b9b2))
* link the documentation and the changelog from the package page ([f93e48f](https://github.com/Terminal-Research/aion-python-sdk/commit/f93e48f48e9a682fea3b6ff2e5652dc388239f14))

## 0.2.0 (2026-11-20)

### ⚠ BREAKING CHANGES

* **files:** a stored file's part keeps the version's address, which works only with authorization, instead of a download link: a task, a checkpoint and a session hold no credential. The server puts a download link in its answers and push notifications on behalf of the caller's usage attribution, and an agent reads a file with `read()` or `link()` of `ConversationFile`, or through `inline_files`; code that fetches `part.url` itself, or hands it to a model, gets no file.
* **adk:** `emit_artifact` is a plain function and takes no invocation context, `emit_artifact(emitter, artifact, ...)`, as in LangGraph: it never awaited anything nor used the context, and `await emit_artifact(emitter, ctx, artifact)` no longer works.
* **adk:** the first argument of `emit_message` is `message`, not `text`, as it takes an iterator of text as well; a call that names it `text=` fails.
* **adk:** an async iterator given to `Thread.reply()` or `Thread.post()` streams text only: an ADK `Event` it yields is left out with a warning instead of becoming a chunk, which sent the model's thoughts and the text of ADK's final event as the answer.
* **langgraph:** a model of the SDK called without `await` - `invoke()` or `stream()` - inside an `async def` node, or `inline_files_sync()` there, fails the task at once on a message with a file to read, with a reason that says to call `ainvoke()` or `astream()`, or to call the model from a synchronous node. It runs on the turn's event loop, which cannot read the file while it waits: such a call fetched the file's address, which refuses a request without authorization, and failed every turn after the one that brought the file, while holding the server for up to 30 s. A call without a file still goes to the model, and the first one in the process logs a warning: it holds every turn of the server until the model answers.
* **langgraph:** `interrupt()` returns the user's answer itself, as LangGraph documents it, not the graph input `{"messages": [HumanMessage]}`: the value of the reply's data part, else the `actionId` of a pressed card button, else its text, whatever files come with it; the reply's files are those of the turn's message, `Thread.from_context(runtime.context).message.files`. A graph that read `interrupt(...)["messages"]` reads the answer directly.
* **adk:** JSON written in the text of a reply to a pause stays text, `{"result": "<text>"}`, and a `ToolConfirmation` confirms only when sent as a data part; text such as `{"confirmed": true}` reaches the agent unconfirmed, as the confirmation's `payload`.
* **authoring:** an iterator that raises while `emit_message`, `aemit_message` or `Thread.reply()`/`Thread.post()` streams it - a model call that fails mid-answer - fails the turn on both frameworks, as the same failure does outside them: no whole message ends the section, and the chunks already sent stay in `aion:stream-delta` without being the answer. The error was logged and the turn completed with the partial text as its answer, which a LangGraph node could also keep in its state as a whole message.
* **a2a:** a message to a framework task that waits for input is read as the user's reply by one rule for both frameworks (`aion.core.a2a.reply_of`): the parts a distribution adds on its own are not the answer, and a message with more than one data part of its own, or whose value does not match the `responseSchema` of the question it answers, is refused with `invalid_payload` while the task keeps waiting. In ADK a reply to a confirmation is ADK's `ToolConfirmation` or a string; other data is refused.

### Features

* **adk:** `emit_message` streams an iterator of text, and the new `aemit_message` an async iterator of text as well, as one section of the streamed answer, ended by the complete `Event` they return; for text, `emit_message` and `Thread.post()` return the `Event` they sent, and `Thread.post()` returns the one that ended the section of an iterator.
* **langgraph:** `emit_message` takes text as well, as a message, and streams an iterator of `str` or `AIMessageChunk`, `llm.stream(...)` say, and the new `aemit_message` an async iterator as well, `llm.astream(...)`: the iterator goes out as one section of the streamed answer, and the whole message that ends it is returned for the node to keep in its state. The model calls that start while the iterator is read stay off LangGraph's `messages` stream, so the answer goes out once.
* **a2a:** the question of a task waiting for input carries what the agent asks about as a data part beside its text: the `interrupt()` value that is not a plain string in LangGraph - the options of a choice, or the actions `HumanInTheLoopMiddleware` asks to review - and the call, `{"name": ..., "args": ...}`, in ADK.
* **adk:** an `LlmAgent` with an `output_schema` answers the client with the object as well, in the task's `structured_response` artifact - one data part holding it as JSON - as a LangGraph agent with a `response_format` does. The object is read from the agent's final response as ADK reads it: the value under its `output_key`, else the text by the schema, whether the model wrote the JSON or gave it to `set_model_response`. The turn's last object is sent; a text that does not match the schema stays text, with a warning; an outbox answers the turn instead.
* **core:** `reply_of` (`aion.core.a2a`) reads a message as the user's reply to a question: its value, text, data, pressed card button and files.
* **a2a:** the question of a task waiting for input carries the JSON Schema of its answer under `responseSchema` in its metadata, beside `interruptId`, when the agent states one: the schema given to LangGraph's `interrupt(value, response_schema=...)` (LangGraph 1.2.12 and later), the schema of `HumanInTheLoopMiddleware`'s `{"decisions": [...]}` answer - one decision per tool call, each one its tool allows - or the one the middleware states in its `per_call` mode, ADK `request_input`'s `response_schema`, and for an ADK confirmation `ToolConfirmation` or a string. A client reads it to know how to answer; the server checks the reply against it before the agent runs. The `server` extra requires `jsonschema` for that check.
* **core:** `question_metadata`, `INTERRUPT_ID_KEY` and `RESPONSE_SCHEMA_KEY` (`aion.core.a2a`) build and name the metadata of the message that asks a question.

### Bug Fixes

* **langgraph:** a graph compiled with a static breakpoint (`interrupt_before`, `interrupt_after`) leaves the task waiting for input there, with the question `Paused before <node>. Send any message to continue.` and `{"next": [...]}` as data, and the next message goes on with the graph as `invoke(None)` does. The task completed at the breakpoint, and the next message started the graph over, so the node after the breakpoint never ran.
* **files:** a part whose URL is a download link to a stored file - its content address with the grant added, as a client sends back a file from an earlier answer, or as an agent hands out `ConversationFile.link()` - becomes that stored file: the address alone and its `aion:file` reference, read from the address, so every reader gets a link of its own. A client's part with the stored file's address becomes it as well. The grant was kept in the task, checkpoint or session for every reader of the conversation until it expired.
* **adk:** with google-adk 2.15 the server's session service passes on `append_events` and `flush_session`, which that release added, so a session service that writes a session's queued events at once, or flushes one session, keeps doing so; every event still goes through the turn's rules and has its inline files stored.
* **langgraph:** an answer the interrupt's `response_schema` refuses (LangGraph 1.2.15 and later) asks the question again and the task keeps waiting, as LangGraph keeps the interrupt; the task failed.
* **a2a:** canonical answer selection prefers `aion:assistant-answer`, then current-turn agent messages, then Stream Delta text. Generic result artifacts remain available through the part readers. The server preserves explicit Assistant Answer updates instead of replacing them with an automatic message copy.
* **chat:** interactive and headless replies use the same canonical answer, reconcile streamed text, and preserve artifact-only answers when saving and restoring conversations.
* **langgraph:** an agent built by `create_agent` with a `response_format` answers the client: the object of its schema goes out as an artifact of the task named `structured_response`, one data part holding it as JSON. With `ToolStrategy` the turn completed without a single event, and with `ProviderStrategy` the client got only the model's JSON text, which still streams beside the artifact.
* **server:** a turn that ends the task with a `Task` in the outbox (`COMPLETED`, `FAILED`, `CANCELED`, `REJECTED`) sends its push notification with that Task and ends its execution; the callback received only `SUBMITTED`, and the task stayed held by the server.
* **langgraph:** a state field declared as `Optional[A2AOutbox]` or `A2AOutbox` is kept out of the checkpoint, as `A2AOutboxField` is: the server gives it LangGraph's untracked channel in the graph it serves, so LangGraph no longer warns that it will refuse to load `aion.core.a2a.models.A2AOutbox`. A compiled graph the server copies keeps the msgpack allowlist LangGraph built from its state schema.
* **files:** download links of stored files are issued on behalf of the caller's usage attribution: the answer to a message and its stream with the message's, a read (`GetTask`, `ListTasks`, `GetContext`, `SubscribeToTask`, `CancelTask`) with the one it declares in `A2A-Extensions` and `Aion-Usage-Attribution`, and a turn's push notifications with that of the message whose turn it is, so they carry working links, which the Files API refuses to issue for the deployment's daemon.
* **files:** a download link is handed out only on behalf of the usage attribution it was issued to, never to another caller or to the deployment's daemon, and a link refused to one of them no longer keeps another from asking for its own.
* **server:** `aion.server.tasks` and `aion.server.contexts` can be imported before any other module of the server; they failed with a circular import.
* **files:** a stored file the storage does not make available to the sender of a turn - one another participant of a shared conversation stored, say - no longer fails every turn that has it in its history: `read()` and `link()` of `ConversationFile` and the conversation's reads raise `ConversationFileForbiddenError` without fetching its address, and the SDK's models and `inline_files` leave it out with `[File "a.pdf" (application/pdf) is not available to this sender and was left out]`.
* **files:** a file whose address refuses a read is reported with what the address answered - it refused access, or no longer serves the file - instead of a download link that may have expired.
* **server:** the push notifications of a turn ask for file links on behalf of the request whose turn it is, a message queued into a running task included, instead of the request that started the task's execution on the server.
* **server:** a cancel runs with the usage attribution its request declares and sends, so what the executor does while cancelling - reading or storing files - is done on the canceller's behalf instead of the deployment's daemon.
* **files:** a part an agent sends with a stored file's address and no `aion:file` reference - an ADK `file_data` part, a LangGraph URL block - gets the reference back, so the client receives a working download link instead of an address that never downloads.
* **files:** a conversation whose history holds a file that is no longer stored - past the 30 days the SDK stores a conversation's files for, or removed earlier - no longer fails every later turn: `read()` and `link()` of `ConversationFile` and the conversation's reads raise `ConversationFileRemovedError` without fetching its address, and the SDK's models and `inline_files` leave it out with `[File "report.pdf" (application/pdf) is no longer available and was left out]`.
* **files:** content a turn read from a stored file is no longer stored again when it reaches the framework's state - a LangGraph graph that returns the messages `inline_files` gave it, an ADK tool that returns the bytes of a file it read: the checkpoint or the session links the stored file it came from, with its retention, instead of gaining a new copy of every such file on every turn.
* **models:** a file Aion's model service refuses is left out with a note on LangGraph, where the call failed with `APIError`, and on ADK whatever the provider's words: the service reports a provider's refusal as the `api_error` event of its stream, with HTTP 200, and the SDK reads the provider's status from the start of its message. The request that checks one file alone is streamed, since the service answers only with a stream: a file the model takes is no longer left out with those it refused, and on ADK such a request no longer fails.
* **models:** a call to Aion's model service without a stream no longer fails: the service answers every request with a stream, which `ChatOpenAI` and LiteLLM could not read as the answer to a request without one. The SDK's models stream every request, and a call without a stream - `invoke()` outside a run that streams the graph's messages, the agent behind an ADK `AgentTool` - gets the answer the chunks make.
* **models:** a file of a model request is known by its stored file wherever the turn knows it - a file of the message in ADK's run request, which names it by an address the session does not name, and the bytes a request carries: a tool's media, a LangGraph block `inline_files` gave the graph - so a file the model refused in one turn is left out in the next, and the warning names the stored file instead of `not stored`. The same bytes with another media type are another file.
* **models:** a request with tools through `aion_lite_llm` no longer fails before it is sent in a project with both frameworks installed: LiteLLM 1.103 and later load their MCP gateway for every request with tools, and the gateway needs an `mcp` release `langchain-mcp-adapters` does not allow. `aion_lite_llm` skips the gateway, which serves only MCP tools that name LiteLLM's proxy.
* **langgraph:** an answer `thread.reply()` or `thread.post()` streams from a model - its `astream()`, or text taken from it - reaches the client once: LangGraph streamed the model call on its own as well, and a second section started the answer over. The model calls that start while the thread reads the iterator stay off the graph's `messages` stream, so what the iterator yields is the answer, with the reply's routing target, and a model call the iterator makes for itself does not reach the client. A call that started before the thread reads the iterator, or one given `tags` in a config of its own, still streams on the graph.
* **langgraph:** the whole message that ends a section `thread.reply()`, `emit_message` or `aemit_message` streamed takes the id its chunks share, so a model's stream that LangGraph streams as well - an iterator read before it was passed to them - no longer reaches the client a second time as a message.
* **langgraph:** a node that emits the chunks of a model call itself - `for chunk in llm.stream(prompt): emit_message(writer, chunk)` - or the message the call returned no longer sends the answer twice: LangGraph streams the call on its own as well, and the server now leaves out the node's copy, with the routing target and metadata it gave the chunks.
* **server:** a push notification the webhook does not acknowledge is tried again: a timeout, a failed connection, HTTP 408, 429 and 5xx get up to five more attempts, after 1, 2, 4, 8 and 16 s, or after the receiver's `Retry-After` up to 16 s; a delivery that gives up is logged as a warning, and the task's outcome counts as pushed only once it is queued, so an outcome that never reached the sender is still pushed when the execution ends. Each webhook receives a task's events in order from a queue of its own, so the stream, `message/send` and a cancel no longer wait for the webhook.
* **files:** a stored file read while the storage service is unavailable for a moment - an error worth retrying, or no link within five seconds - raises the new `ConversationFileUnavailableError` without fetching the file's address, and the SDK's models fail the turn with it as the reason. The failure is remembered for five seconds, not a minute: every read of the file in that minute, its owner's included, fetched the address and failed with `The address refused access`, and so did reads right after the service was back.
* **server:** the SDK runs on a2a-sdk 1.3.1, pinned exactly: the metadata of a `CancelTask` request reaches `AgentExecutor.cancel`, a cancel that fails no longer writes over a task's outcome, the queues of a task whose execution fails to start are closed, a message that names only a task is given the task's context, and a v0.3 call with invalid params is answered with `-32602`. A Task an agent ends the task with from its outbox has its outcome applied through a2a-sdk's event consumer, which now drops a status update for a task that is terminal already, so that outcome is still pushed. a2a-sdk's plugins (`a2a.plugins`) are not run by the server.
* **langgraph:** a graph that stops on several `interrupt()` calls at once - parallel nodes of one step - no longer fails the task on the answer: the questions are asked one per turn, and each answer resumes one interrupt by its id, the one its message names under `interruptId` in its metadata, else the one asked. An answer that names an interrupt which no longer waits leaves the graph as it is and asks the waiting question again.

## 0.1.0 (2026-11-16)

The first final release of `aionto-sdk`. Changes are listed here from this
release on.
