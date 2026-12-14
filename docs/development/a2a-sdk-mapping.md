# a2a-sdk to Aion mapping

The agent server is built on a2a-sdk's server package (`a2a.server`, pinned in
`pyproject.toml`). This page maps every a2a-sdk server entry point the SDK
touches to what Aion does with it, so a change on either side can be checked
against the other. It describes the code as it is; update it in the same
change as the code, and on every a2a-sdk bump (see `AGENTS.md`).

Status of an entry point:

| Status | Meaning |
|---|---|
| as is | Used unchanged. |
| extended | Subclassed; the override delegates to a2a-sdk and adds around it. |
| replaced | Subclassed or reimplemented; Aion's body stands in for a2a-sdk's. |
| not used | Available in a2a-sdk and deliberately left out. |
| added | Aion's own, with no a2a-sdk counterpart. |

`tests/unit/server/test_sdk_override_parity.py` holds the same list of
overrides as [Overridden methods](#overridden-methods), and
`tests/unit/server/test_a2a_sdk_mapping.py` checks that the two agree.

## JSON-RPC methods

Every method the JSON-RPC endpoint answers. The A2A 1.0 methods are
`JsonRpcDispatcher.METHOD_TO_MODEL`, the A2A 0.3 methods
`JSONRPC03Adapter.METHOD_TO_MODEL`, which serves each one through the 1.0
handler; `tests/unit/server/core/test_a2a_surface.py` pins both lists and the
routes, and `tests/unit/server/test_a2a_sdk_mapping.py` checks this table
against them.

| Method | Protocol | Status | Aion | What differs |
|---|---|---|---|---|
| `SendMessage` | 1.0 | extended | `AionRequestHandler.on_message_send` | Answers with a `Task`, never a bare `Message`; context admission, extension verification, the route (a continued task checked against its route, or the executor a new task goes to) and file preprocessing run first. |
| `SendStreamingMessage` | 1.0 | extended | `AionRequestHandler.on_message_send_stream`, `AionJsonRpcDispatcher._process_streaming_request` | Extensions verified before the SSE headers; the stream opens and closes with the stored `Task`. |
| `GetTask` | 1.0 | extended | `AionRequestHandler.on_get_task` | The caller's own tasks only; answered with working file links. |
| `ListTasks` | 1.0 | extended | `AionRequestHandler.on_list_tasks` | The caller's own tasks only; opaque page cursors; answered with working file links. |
| `CancelTask` | 1.0 | extended | `AionRequestHandler.on_cancel_task` | The caller's own tasks only. |
| `SubscribeToTask` | 1.0 | extended | `AionRequestHandler.on_subscribe_to_task` | The caller's own tasks only; the stream closes with the stored `Task`. |
| `CreateTaskPushNotificationConfig` | 1.0 | extended | `AionRequestHandler.on_create_task_push_notification_config` | The task's initiator only; on a hosted server the URL must be public. |
| `GetTaskPushNotificationConfig` | 1.0 | extended | `AionRequestHandler.on_get_task_push_notification_config` | The task's initiator only. |
| `ListTaskPushNotificationConfigs` | 1.0 | extended | `AionRequestHandler.on_list_task_push_notification_configs` | The task's initiator only. |
| `DeleteTaskPushNotificationConfig` | 1.0 | extended | `AionRequestHandler.on_delete_task_push_notification_config` | The task's initiator only. |
| `GetExtendedAgentCard` | 1.0 | as is | - | The card declares no extended card: `UnsupportedOperationError` (`-32004`). |
| `message/send` | 0.3 | as is | through `SendMessage` | |
| `message/stream` | 0.3 | extended | `AionJSONRPC03Adapter._process_streaming_request`, `_AionRequestHandler03.on_message_send_stream` | LF event delimiters; extensions verified before the stream opens; an unexpected failure ends it with a bare `Internal error`. |
| `tasks/get` | 0.3 | as is | through `GetTask` | |
| `tasks/cancel` | 0.3 | as is | through `CancelTask` | |
| `tasks/resubscribe` | 0.3 | extended | `AionJSONRPC03Adapter._process_streaming_request`, `_AionRequestHandler03.on_subscribe_to_task` | LF event delimiters; an unexpected failure ends it with a bare `Internal error`. |
| `tasks/pushNotificationConfig/set` | 0.3 | as is | through `CreateTaskPushNotificationConfig` | |
| `tasks/pushNotificationConfig/get` | 0.3 | as is | through `GetTaskPushNotificationConfig` | |
| `tasks/pushNotificationConfig/list` | 0.3 | as is | through `ListTaskPushNotificationConfigs` | |
| `tasks/pushNotificationConfig/delete` | 0.3 | as is | through `DeleteTaskPushNotificationConfig` | |
| `agent/getAuthenticatedExtendedCard` | 0.3 | as is | through `GetExtendedAgentCard` | |
| `GetContexts` | Aion | added | `AionJsonRpcDispatcher._handle_method_extension` | The Context extension; errors in a2a-sdk's format, `A2A-Version` checked, a call without it served. |
| `GetContext` | Aion | added | `AionJsonRpcDispatcher._handle_method_extension` | As `GetContexts`. |
| `DeleteContext` | Aion | added | `AionJsonRpcDispatcher._handle_method_extension` | As `GetContexts`. |

## Deployment modes

| a2a-sdk mode | Selected by | Aion |
|---|---|---|
| Single process: plain `TaskStore`, no `event_stream` | no `POSTGRES_URL` | `InMemoryTaskStore`; a2a-sdk wraps it in `LegacyTaskStoreAdapter`. One server only. |
| Cluster: `VersionedTaskStore` with a `TaskEventStream` | `POSTGRES_URL` set | `PostgresVersionedTaskStore` over `PostgresTaskStore`, with a2a-sdk's `DatabaseTaskEventStream`. Any number of servers of one agent. |

`StoreManager` picks the pair; `AppFactory` hands it to `AionRequestHandler`.

## Cluster mode

| a2a-sdk | Status | Aion | Why |
|---|---|---|---|
| `VersionedTaskStore` contract | as is | `PostgresVersionedTaskStore` implements it | The contract is a2a-sdk's: version per task, compare-and-swap, `CANCELED` overwrites a non-terminal task, event journaled in the same transaction. |
| `VersionedDatabaseTaskStore` | not used | `PostgresVersionedTaskStore` | It stores a task as one row with JSON columns; Aion's `tasks` keeps history and artifacts in `task_messages` and `task_artifacts`, with `agent_id` and `owner_scope`, and contexts reference it. The version and journal tables are a2a-sdk's own models. |
| `TaskVersionModel`, `TaskEventModel` (`task_versions`, `task_events`) | as is | written by `PostgresVersionedTaskStore`, created by migration `008` | Same columns as a2a-sdk's revision `b5e3d1c8a2f7`, in Aion's schema and migration chain. Migration `012` adds an index of Aion's own on `task_events (task_id, seq)`. |
| `a2a/migrations` | not used | `aion.db.postgres.migrations` | All of the SDK's tables come from one migration chain; see [Database migrations](#database-migrations). |
| `DatabaseTaskEventStream` | as is | `StoreManager`, `create_table=False` | Polls the journal every 0.5 s; the index on `(task_id, seq)` (revision `012`) answers each poll from the new rows. Built without an `owner_resolver`, so it reads the journal unfiltered: the handler checks the caller's access to a task before it subscribes, and a running turn follows only its own task (`ClusterTaskOutcomes`). |
| `LegacyTaskStoreAdapter` | as is | in-memory store | a2a-sdk applies it to any plain store. |
| `TaskVersion`, `StoredTask`, `ConcurrentTaskModificationError` | as is | stores, task manager, registry | `ConcurrentTaskModificationError` is also the refusal of a write into a context being deleted, and of a write that would move a terminal task to another state. |

What a2a-sdk's cluster mode does not provide, and Aion does not add either:

| Missing upstream | Consequence here |
|---|---|
| Exclusive execution of a task | Two servers can execute one task at once; the version decides which writes land. A message into a running task whose executor refuses one (`TaskExecutor.message_to_busy_task`, `"refuse"` for an executable extension) is refused with `task_busy` before a2a-sdk sees the message; one task per context is the extension's own rule (the evolution extension refuses a second task `REJECTED` with `context_busy`). Turns of different tasks in one context are kept apart by Aion (see the turns row below). |
| `AgentExecutor.cancel` on the executing server for a remote cancel | While a turn runs, its request executor follows the task's journal (`TaskOutcomes`, `aion.server.tasks.outcomes`). An outcome another writer stored - a remote cancel, an abandoned task's settlement - stops the turn as a cancel on that server does: the executor's `cancel` with the 15 s grace period, nothing the turn yields afterwards written, the turn torn down past the grace. The `CANCELED` the stopped turn writes through its queue meets the other writer's version; a2a-sdk rereads the task and ends the run with the stored outcome. A turn that a2a-sdk tears down first, when its write meets the new version, asks its executor to stop as well. |
| Journal cleanup | `task_events` grows with every stored event of a task while the task exists. |
| A wait hook in `DatabaseTaskEventStream` | A remote subscriber sees events up to one poll interval late. |

What Aion adds on top of cluster mode:

| Addition | Where | Why |
|---|---|---|
| A stream from the journal closes with the stored `Task` | `AionRequestHandler.on_subscribe_to_task`, `TerminalTaskProjection` | The streaming contract: every stream opens and closes with a `Task`. |
| A terminal task is final | `AionTaskManager._save_task` | The producer saves `Task` and `Message` events itself (`AionEventPipeline._save_silently`); after the consumer rereads a task another server cancelled, that save would otherwise pass the version check. A write in another state is refused; a write in the same state - a late reply or artifact - writes nothing. |
| A Task that ends the task reaches its outcome through the queue | `AionEventPipeline._save_before_outcome` | The producer saves the Task's content itself, in the status the task holds, and queues its outcome as a status update: the consumer ends an execution and pushes its outcome only on an update it applies, and drops an update for a task that is terminal already. |
| The writes of one server's task manager take turns | `AionTaskManager._save_task` | The consumer and the producer's own saves share one manager; without turns, one would be refused as stale because of the other. |
| Version row locked before task row everywhere | `PostgresVersionedTaskStore.save`, `PostgresTaskStore.delete`, `PostgresContextCatalog.finish_deletion` | A write and a delete of one task cannot deadlock. |
| Shutdown stops the running turns before anything is drained | `_AgentServer.shutdown` (`aion.server.server`), `AppFactory.stop_turns`, `AionAgentRequestExecutor.stop_turns` | a2a-sdk's drain cancels an execution without calling `AgentExecutor.cancel`. Right after the server stops accepting, every running turn's executor is asked to stop (`TaskExecutor.cancel`), and the turns whose executor can stop them are awaited together for the turns' window of `AION_SHUTDOWN_TIMEOUT` (15 s of the default 25 s, `aion.server.shutdown`); a turn that ends without an outcome is closed `FAILED` with `server_shutdown`, which closes the open stream too. uvicorn's `timeout_graceful_shutdown` (5 s by default) then bounds the wait for the connections still open. |
| Shutdown settles interrupted tasks as `FAILED` and pushes them | `AionActiveTaskRegistry.aclose` | The execution is gone; the write is versioned, so a task another server moved on keeps its state. No execution is left to push the settled task either, so the registry queues its push and gives the sender's queues what is left of the settlement's share of `AION_SHUTDOWN_TIMEOUT`. |
| An outcome stored past the consumer is pushed | `AionActiveTaskRegistry._remove_task`, `TerminalTaskPushSender.push_unsent_outcome`, `AionTaskManager.written_outcome` | When the agent raises, a2a-sdk's consumer writes `FAILED` once it has handled what the agent sent before raising, and pushes nothing for it. Once the execution is over, an outcome the task's manager wrote and no event queued is pushed as the stored `Task`; so is one a cancelled consumer stopped before it was queued. |
| An interrupted `ActiveTask` is closed once its consumer has handled the interrupt | `AionActiveTaskRegistry._on_task_interrupted`, `AionActiveTaskRegistry._close_interrupted_task` | a2a-sdk keeps an `ActiveTask` until its task is terminal, or with `interrupted_task_timeout` until it has sat that long in `INPUT_REQUIRED` or `AUTH_REQUIRED`; Aion closes it as soon as the task gets there, so the next turn starts a fresh one on whichever server it reaches. The consumer pushes the interrupt and hands it to subscribers after the write, so the close waits for it; until then the object is not handed out. |
| Abandoned tasks are settled as `FAILED` | `aion.server.tasks.abandoned`, `AionRequestHandler.sweep_abandoned_tasks`, `AionRequestHandler._settle_if_abandoned` | Cluster mode does not detect a dead server, and its tasks would stay running forever. A task `SUBMITTED` or `WORKING` without a durable write for longer than `AION_STALE_TASK_TIMEOUT` (an hour by default) is taken for abandoned - a time comparison on the database's clock, no lease or heartbeat - and settled with `aion:settledReason=task_abandoned` by any server whose process does not run its turn: a background sweep, or a message into the task. The write is a2a-sdk's own, at the version read, with its journal event, as for a remote cancel: a task that moved keeps its state, and a live owner stops its turn as after a remote cancel. |
| One turn of the framework executor at a time in a context | `aion.server.tasks.turns` (`ConversationTurns`), `ContextAdmission.turn` and `swap_turn`, `AionRequestContextBuilder.build`, `AionAgentRequestExecutor._execute`, `LinkedFilesSaver`, `TurnSessionService` | Every turn of a context reads and writes the same framework state, and a2a-sdk runs a new task's turn beside another task's. The turn is recorded in the context's reservation (`context_reservations.turn_task_id`, `turn_taken_at`, migration `012`) with one conditional write; a message that would start another task's turn while one holds the context is refused with `context_busy` before a2a-sdk creates a task. The turn takes the context again as it starts and releases it as it ends; a context whose holding task has ended, or whose turn's task was never stored or waits for input for `LEFT_TURN_SECONDS`, is free. Every write of the framework state checks that its turn still holds the context (`check_turn_holds_context`), so a turn cancelled on another server writes nothing after another turn took over. |
| A turn whose queue lost its consumer is stopped | `AionAgentRequestExecutor._run_turn` | When the consumer fails - a store write other than a version conflict - a2a-sdk closes the run's queue and drops what the producer writes, without cancelling it. Before each event the request executor checks `EventQueue.is_closed()` and, once it is closed, calls the executor's `cancel` and ends the turn without writing. |
| Inline file content stripped from journaled events | `PostgresVersionedTaskStore._persistable_event` | The journal is persistence too. |
| Version rows removed with a deleted context's tasks | `PostgresContextCatalog.finish_deletion` | A late write of a removed task is then stale, and as a new task admission refuses it. |
| Journal events removed with their task | `PostgresTaskStore.delete`, `PostgresContextCatalog.finish_deletion` | `task_events` has no foreign key to the task, so an explicit `DELETE` in the task's transaction removes them: deleting a task or a context leaves nothing of it in the journal. |

## Overridden methods

| Aion | a2a-sdk | Status | What differs and why | Tested by |
|---|---|---|---|---|
| `AionRequestHandler._setup_active_task` | `DefaultRequestHandlerV2._setup_active_task` | extended | Context admission, extension verification, the route and preprocessing (file uploads) run first, so a refused message leaves nothing behind. The route: the waiting task a message without a task id continues, of the executor it addresses, named on the message; a continued task checked against its route (`AionAgentRequestExecutor.admit_continuation`: `extension_unavailable` without its executor here, `task_busy` for a running task whose executor refuses a message); a message to a framework task waiting for input read as the user's reply (`_require_reply`: `invalid_payload` for more than one data part of its own, or a value that does not match the question's `responseSchema`, `aion.server.a2a.replies`); the executor a new task goes to (`AionAgentRequestExecutor.route`), kept on the call context; a message that starts a task checked as the user's and carrying something (`_require_new_task_message`: `invalid_payload` for a message that is not `ROLE_USER`, or whose parts are all empty text); and whether the message starts a turn of the framework executor (`TAKES_TURN_STATE_KEY`). A setup that fails after the message took its context gives the context up (`AionRequestContextBuilder.withdraw_turn`). | `test_context_admission_a2a_jsonrpc.py`, `test_preprocessor_ordering.py`, `test_extension_admission_postgres.py`, `test_reply_admission.py`, `test_context_turns_parity.py`, `test_new_task_admission.py`, `test_new_messages.py` |
| `AionRequestHandler.on_get_task` | `DefaultRequestHandlerV2.on_get_task` | extended | A caller without individual access gets `TaskNotFoundError`. The task is answered through `_with_working_links`. | `test_token_isolation_a2a_jsonrpc.py` |
| `AionRequestHandler.on_list_tasks` | `DefaultRequestHandlerV2.on_list_tasks` | extended | A caller without individual access lists nothing. The tasks are answered with working file links. | `test_token_isolation_a2a_jsonrpc.py` |
| `AionRequestHandler.on_cancel_task` | `DefaultRequestHandlerV2.on_cancel_task` | extended | Individual access check; local and remote cancellation are a2a-sdk's. The cancel is recorded while it runs, so `on_subscribe_to_task` does not wait on the lock a local cancel holds. | `test_cluster_mode_postgres.py`, `test_owner_isolation_postgres.py`, `test_resubscribe_contract.py` |
| `AionRequestHandler._write_cancel` | `DefaultRequestHandlerV2._write_cancel` | extended | Queues the push notification of the `CANCELED` task a remote cancel wrote: neither this server nor the executing one delivers it otherwise. | `test_remote_cancel_push.py` |
| `AionRequestHandler.on_message_send` | `DefaultRequestHandlerV2.on_message_send` | extended | A bare `Message` result is answered with the stored `Task`. | `test_unary_task_contract.py` |
| `AionRequestHandler.on_message_send_stream` | `DefaultRequestHandlerV2.on_message_send_stream` | extended | `TerminalTaskProjection`: the stream opens and closes with the stored `Task`. | `test_stream_contract_parity.py`, `test_terminal_task_projection.py` |
| `AionRequestHandler.on_subscribe_to_task` | `DefaultRequestHandlerV2.on_subscribe_to_task` | extended | Individual access check; the terminal-task refusal is checked before `TerminalTaskProjection`, which closes the local and the remote stream alike with the stored `Task`. A task this server is cancelling is served as its snapshot, then its outcome once the cancel is over, without waiting on the lock the cancel holds. | `test_resubscribe_contract.py`, `test_cluster_mode_postgres.py` |
| `AionRequestHandler.on_create_task_push_notification_config` | `DefaultRequestHandlerV2.on_create_task_push_notification_config` | extended | Individual access check. | `test_token_isolation_a2a_jsonrpc.py` |
| `AionRequestHandler.on_get_task_push_notification_config` | `DefaultRequestHandlerV2.on_get_task_push_notification_config` | extended | Individual access check. | `test_token_isolation_a2a_jsonrpc.py` |
| `AionRequestHandler.on_list_task_push_notification_configs` | `DefaultRequestHandlerV2.on_list_task_push_notification_configs` | extended | Individual access check. | `test_token_isolation_a2a_jsonrpc.py` |
| `AionRequestHandler.on_delete_task_push_notification_config` | `DefaultRequestHandlerV2.on_delete_task_push_notification_config` | extended | Individual access check. | `test_token_isolation_a2a_jsonrpc.py` |
| `AionActiveTaskRegistry.get` | `ActiveTaskRegistry.get` | replaced | A finished `ActiveTask`, or an interrupted one waiting to be closed, is reported as absent, so the handler serves the task from the store or the journal. | `test_cluster_mode_postgres.py` |
| `AionActiveTaskRegistry.get_or_create` | `ActiveTaskRegistry.get_or_create` | replaced | Builds `AionTaskManager` and a per-task `TerminalTaskPushSender`, populates the execution scope. A finished `ActiveTask` is replaced, as in a2a-sdk, and closed first; an interrupted one is waited for until it has closed. Keeps a2a-sdk's owner check on a cache hit and passes `event_stream` and the registry's `plugins` through, as a2a-sdk does; the handler gives it none (see [Not used](#not-used)). | `test_sdk_override_parity.py`, `test_task_interrupt_teardown.py` |
| `AionActiveTaskRegistry._remove_task` | `ActiveTaskRegistry._remove_task` | extended | Drops the task manager with the entry, on a2a-sdk's terms: only while the finished object is the registered one, not a newer one under the same id. Then pushes an outcome the execution stored without pushing. | `test_task_interrupt_teardown.py`, `test_active_task_registry_shutdown.py` |
| `AionActiveTaskRegistry.aclose` | `ActiveTaskRegistry.aclose` | extended | Settles tasks the drain interrupted as `FAILED` (`server_shutdown`), queues their pushes and waits for the push queues within the settlement window. | `test_active_task_registry_shutdown.py`, `persistence/test_restart.py` |
| `AionTaskManager.invalidate` | `TaskManager.invalidate` | extended | The next store read becomes the baseline state for transitions. | `test_task_manager.py` |
| `AionTaskManager.get_task` | `TaskManager.get_task` | extended | Records the state the store read brought back. | `test_task_manager.py` |
| `AionTaskManager.ensure_task_id` | `TaskManager.ensure_task_id` | extended | Records the state the store read brought back. | `test_task_manager.py` |
| `AionTaskManager._save_task` | `TaskManager._save_task` | extended | Serializes the manager's writes. Refuses a write that changes a terminal state and skips a write that keeps it. Fills a missing status timestamp before storage and delivery. Adds the message a task stops on - its outcome, or an interrupt's question - to the end of its history while it stays in `status.message` (`record_closing_message`; the server's own settlements do the same). Schedules the `ActiveTask` teardown on a move into `INPUT_REQUIRED` or `AUTH_REQUIRED`. | `test_task_manager.py`, `test_task_manager_postgres.py` |
| `AionTaskManager.process` | `TaskManager.process` | extended | Fills missing status timestamps before storage and delivery. Stores a standalone `Message` as a status update, and keeps the current message in status on an update that brings none - the final status, or a `WORKING` update that only changes metadata (an executable extension's object). A status message already recorded in history is cleared from the status before the base class would move it there again. | `test_task_manager.py`, `test_events.py`, `test_push_notifications.py` |
| `AionTaskManager.update_with_message` | `TaskManager.update_with_message` | extended | A status message already recorded in history - the question an interrupted task stopped on - is cleared from the status instead of being moved into history again when the reply arrives. | `test_task_manager.py`, `test_task_interrupt_teardown.py` |
| `AionJsonRpcDispatcher.handle_requests` | `JsonRpcDispatcher.handle_requests` | extended | Routes Aion's method extensions; every standard method goes to a2a-sdk. A method extension answers errors in a2a-sdk's format (`ErrorInfo` details) and checks `A2A-Version` by its rule, except that a call without the header is served. | `test_method_extension_bindings.py`, `test_jsonrpc_dispatcher.py`, `test_error_format.py` |
| `AionJsonRpcDispatcher._process_streaming_request` | `JsonRpcDispatcher._process_streaming_request` | extended | Verifies a send's extension activation before the SSE headers go out. | `test_jsonrpc_dispatcher.py` |
| `AionJsonRpcDispatcher._create_response` | `JsonRpcDispatcher._create_response` | extended | LF event delimiters in SSE, safe through tunnels. A stream that fails with an exception that is neither an A2A nor a JSON-RPC error ends with a bare `Internal error` event; the exception is logged with its traceback. | `test_jsonrpc_dispatcher.py`, `test_internal_error_a2a_jsonrpc.py` |
| `AionJsonRpcDispatcher._generate_error_response` | `JsonRpcDispatcher._generate_error_response` | extended | a2a-sdk answers an unexpected exception with `InternalError(message=str(e))`, built in the `except` clause that caught it, so a database error would hand the client the database's address, SQL and its parameters. Such an answer becomes a bare `InternalError` (`internal_errors.answered_unexpected_error` reads the exception being handled); an `InternalError` raised with a message of its own keeps it. | `test_internal_error_a2a_jsonrpc.py` |
| `AionJSONRPC03Adapter._process_streaming_request` | `JSONRPC03Adapter._process_streaming_request` | extended | The A2A 0.3 streams follow the 1.0 binding's rules: LF event delimiters, and a `message/stream` whose extensions fail verification refused with `-32602` before the stream opens. | `test_v03_streams.py` |
| `AionJSONRPC03Adapter._generate_error_response` | `JSONRPC03Adapter._generate_error_response` | extended | As `AionJsonRpcDispatcher._generate_error_response`, for the A2A 0.3 methods. | `test_internal_error_a2a_jsonrpc.py` |
| `_AionRequestHandler03.on_message_send_stream` | `RequestHandler03.on_message_send_stream` | extended | The adapter's handler: an unexpected exception of the stream is logged and raised as a bare `InternalError`, which a2a-sdk's adapter renders as `Internal error`; it would render the exception's text. | `test_internal_error_a2a_jsonrpc.py` |
| `_AionRequestHandler03.on_subscribe_to_task` | `RequestHandler03.on_subscribe_to_task` | extended | As `on_message_send_stream`. | `test_internal_error_a2a_jsonrpc.py` |
| `AionRequestContextBuilder.build` | `RequestContextBuilder.build` | replaced | Builds the context without referred tasks. The waiting task a message with a `contextId` and no `taskId` continues - the caller's newest task of the handler the message addresses, if it waits for input - is found by `interrupted_task` before the task is set up and named on the message. A message that starts a turn of the framework executor takes its context for the task's turn (`ConversationTurns.take`), or is refused with `context_busy` while another task's turn holds it. | `test_request_context_builder.py`, `test_preprocessor_ordering.py`, `test_context_turns_parity.py` |
| `AionAgentRequestExecutor.execute` | `AgentExecutor.execute` | replaced | Runs the task on the executor the pool gives it - the agent's framework executor, or the executable extension's the request handler routed the task to - through `AionEventPipeline`; a turn that raises fails its task, and an executor's refusal (`ExtensionRejection`) rejects it. The turn's preparation - its runtime context, route, files and pipeline - fails the task the same way: anything but an `A2AError` there is logged and closes the task `FAILED` with `CRASH_REASON`, after announcing a new task. A new task is built from the message alone (`_new_task`, not a2a-sdk's `new_task_from_user_message`, which refuses an empty text part): the message is kept as it arrived, an empty text part beside a file included, and, as everywhere in a2a-sdk, the task takes none of the request's metadata; its `SUBMITTED` status is stamped when it is built, so no status of the turn carries an earlier time. The turn's first status update the task keeps moves it to `WORKING`; a turn that opens with anything else - an artifact, a streamed chunk, a message or task the pipeline stores silently - gets a `WORKING` without a message right before it. A resumed task is set `WORKING` before its turn runs. | `test_request_executor.py`, `test_event_pipeline.py`, `test_request_metadata_postgres.py`, `test_events.py`, `test_streaming.py`, `test_push_notifications.py` |
| `AionAgentRequestExecutor.cancel` | `AgentExecutor.cancel` | replaced | Activates none of the request's extensions. Asks the task's executor to stop its turn; a running turn whose executor can stop it gets up to 15 s to end, and `CANCELED` is written into the run's queue unless the turn closed the task itself. Runs only for a task this server holds. | `test_request_executor.py`, `test_turns.py` |
| `TerminalTaskPushSender.send_notification` | `PushNotificationSender.send_notification` | replaced | Sends the stored `Task` in place of a non-active status update. | `test_terminal_push_sender.py` |
| `AionPushNotificationSender.send_notification` | `BasePushNotificationSender.send_notification` | replaced | Queues the event for each webhook instead of posting it: a worker per webhook and task delivers in order, retrying a timeout, a failed connection, 408, 429 and 5xx after 1, 2, 4, 8 and 16 s (`Retry-After` honoured up to 16 s). A config store that cannot be read is logged and nothing is queued. The event is sent with working file links. | `test_push_sender.py`, `test_push_retries.py` |
| `AionPushNotificationSender._dispatch_notification` | `BasePushNotificationSender._dispatch_notification` | replaced | Delivers one event to one webhook with the same retries: a URL check that raises rejects the URL; credentials without a scheme go as `Bearer`; logs status and timing, a retried attempt at INFO and a delivery that gives up at WARNING. The headers come from `_webhook_headers`, not a2a-sdk's `_build_headers`, which sends no `Authorization` without a scheme; a2a-sdk's push plugin hooks are not run (see [Not used](#not-used)). | `test_push_sender.py`, `test_push_retries.py` |
| `InMemoryTaskStore.save` | `TaskStore.save` | replaced | Owner fixed by the first write; refuses a write into a deleted context. | `test_store_owner_parity.py` |
| `InMemoryTaskStore.get` | `TaskStore.get` | replaced | Scoped to the caller's owner; `None` is unscoped. | `test_store_owner_parity.py` |
| `InMemoryTaskStore.delete` | `TaskStore.delete` | replaced | Scoped to the caller's owner. | `test_store_owner_parity.py` |
| `InMemoryTaskStore.list` | `TaskStore.list` | replaced | Scoped to the caller's owner, opaque page cursors. | `test_store_owner_parity.py` |
| `PostgresTaskStore.save` | `TaskStore.save` | replaced | Aion's schema: head row, message and artifact tables, owner fixed by the first write, admission check for a new task. | `test_postgres_task_store.py`, `test_store_owner_parity.py` |
| `PostgresTaskStore.get` | `TaskStore.get` | replaced | Hydrates history and artifacts from one snapshot. | `test_postgres_task_store.py` |
| `PostgresTaskStore.delete` | `TaskStore.delete` | replaced | Removes the version row with the task, as a2a-sdk's versioned store does, locking it first. | `test_versioned_store_postgres.py` |
| `PostgresTaskStore.list` | `TaskStore.list` | replaced | Keyset pagination with filter-bound page tokens. | `test_postgres_task_store.py` |
| `PostgresVersionedTaskStore.save` | `VersionedTaskStore.save` | replaced | a2a-sdk's contract over Aion's schema; strips inline file content from the journaled event. | `test_versioned_store_postgres.py` |
| `PostgresVersionedTaskStore.get` | `VersionedTaskStore.get` | replaced | Task and version from one snapshot; a task without a version row reads as `MISSING`. | `test_versioned_store_postgres.py` |
| `PostgresVersionedTaskStore.delete` | `VersionedTaskStore.delete` | replaced | Delegates to `PostgresTaskStore.delete`. | `test_versioned_store_postgres.py` |
| `PostgresVersionedTaskStore.list` | `VersionedTaskStore.list` | replaced | Delegates to `PostgresTaskStore.list`. | `test_store_owner_parity.py` |

## Database migrations

a2a-sdk ships Alembic migrations for its tables in `a2a/migrations`, run by its
`a2a-db` command. The SDK never runs them. Every table in the `aion` schema,
the ones built on a2a-sdk's models included, comes from the SDK's own chain in
`aion.db.postgres.migrations`, so one `alembic_version` says where a database
stands.

Every a2a-sdk revision is listed below, one row per table it touches, with the
SDK revision that makes the same change or `not applied` and the reason.
`tests/unit/db/test_a2a_migration_registry.py` fails when the installed
a2a-sdk has a revision this table does not list, or lists one it does not
have. `tests/integration/db/test_a2a_tables_match_models.py` compares the
tables after the SDK migrations with a2a-sdk's models: columns, types,
nullability, keys and indexes, plus the indexes the SDK adds of its own
(`SDK_INDEXES` there).

| a2a-sdk revision | Change | Aion revision | Why |
|---|---|---|---|
| `6419d2d130f6` | `tasks`: `owner`, `last_updated`, index on both | not applied | Aion's `tasks` is its own table, scoped by `owner_scope`. |
| `6419d2d130f6` | `push_notification_configs`: `owner`, index on `owner` | `009` | Created with both; added to a table a2a-sdk's store created without them. |
| `38ce57e08137` | `tasks`: `protocol_version` | not applied | Aion's `tasks` is its own table. |
| `38ce57e08137` | `push_notification_configs`: `protocol_version` | `009` | Created with it; added to a table that lacks it. |
| `b5e3d1c8a2f7` | `task_versions`, `task_events`, index on `task_events.task_id` | `008` | Same columns. |

When an a2a-sdk upgrade brings a revision, write an SDK revision that makes
the same change to the tables Aion keeps on a2a-sdk's models, or mark the part
`not applied` with the reason, and add its rows here in the same change.

## Used as is

| a2a-sdk | Where |
|---|---|
| `ActiveTask` | built by `AionActiveTaskRegistry` |
| `TaskUpdater`, `EventQueue` | `AionAgentRequestExecutor`, `AionEventPipeline` |
| `add_a2a_routes_to_fastapi`, `create_agent_card_routes` | `AppFactory._build_app` |
| A2A 0.3 compatibility (`enable_v0_3_compat=True`) | `AionJsonRpcDispatcher`, which installs `AionJSONRPC03Adapter` as the adapter |
| `InMemoryPushNotificationConfigStore` | `PushNotificationFactory` |
| `DatabasePushNotificationConfigStore` | `AionDatabasePushNotificationConfigStore`, built by `PushNotificationFactory`: a `MultiFernet` of every `ENCRYPTION_KEY` in place of the single key, and `create_table=False`, since the table comes from migration `009` |
| `validate_push_notification_url` as `push_url_validator` of `DefaultRequestHandlerV2` and `BasePushNotificationSender` | `AppFactory`, on a server the platform hosts only (`push_url_validator()`) |
| `resolve_user_scope`, `OwnerResolver` | default owner resolver of the stores and the agent |
| `a2a.plugins.otel.OpenTelemetryPlugin` | `AionRequestHandler`, alone in the handler's plugin manager: the span of each A2A method (`SendMessage`, `GetTask`, ...), with the task and context ids, inside the request's span that `TracingMiddleware` opens; the agent turn's span, which `AionAgentRequestExecutor.execute` opens, sits inside it. Aion opens its own spans with the OpenTelemetry API (`aion.server.opentelemetry.traced`), not with a2a-sdk's deprecated `a2a.utils.telemetry`. a2a-sdk marks the plugin experimental: it may change in any release without a deprecation period. Creating it switches the deprecated per-method tracing off for the process, and `A2A_OTEL_PLUGIN_ENABLED=false` leaves the plugin opening no spans while that tracing stays off; a2a-sdk's own modules still import `a2a.utils.telemetry`, which warns with a `DeprecationWarning` when OpenTelemetry is installed. |

## Not used

| a2a-sdk | Why |
|---|---|
| `interrupted_task_timeout` of `DefaultRequestHandlerV2` and `ActiveTaskRegistry` | `AionActiveTaskRegistry` closes an `ActiveTask` as soon as its task is interrupted (see [Cluster mode](#cluster-mode)), so there is nothing left for the timeout to release. |
| `validate_required_extensions` of `DefaultRequestHandlerV2` | The agent card declares every extension with `required=False` (`aion.server.agent.card`), so the check has nothing to refuse. |
| `validate_input_modes` of `DefaultRequestHandlerV2` | It compares a part's media type with the card's modes literally, so the `image/*` an `image` mode stands for would refuse every `image/png`; and it runs after the file preprocessors. A part the agent cannot take is refused by the file handling, which says why. |
| Other plugins (`a2a.plugins`) | `AionRequestHandler` passes a manager of its own, holding `OpenTelemetryPlugin` alone, instead of the global one. Aion's registry, task manager and push sender stand where a2a-sdk runs the execution, task-event and push hooks, so a manager set with `a2a.plugins.set_global` would run only the hooks around each request. |
| `DefaultRequestHandler` (v1) and `QueueManager` | The server is built on `DefaultRequestHandlerV2`. |
| `a2a.server.tasks.InMemoryTaskStore`, `DatabaseTaskStore` | Aion's stores keep owner scope, context admission and Aion's schema. |
| `VersionedDatabaseTaskStore` | See [Cluster mode](#cluster-mode). |
| gRPC and REST transports | The A2A methods are served over JSON-RPC; the Context extension adds its own HTTP+JSON routes. |
