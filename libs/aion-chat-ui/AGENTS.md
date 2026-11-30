# Aion Chat UI Agent Notes

This package contains the standalone React/Ink terminal chat UI for Aion Chat.
It is packaged into the Python SDK through `npm run stage:python`, which copies
the built CLI bundle into the repository's `src/aion/cli/bin/cli.mjs`.

The package is released with the SDK, under its version: one `make release` in
the repository root publishes `aionto-sdk` to PyPI and this package to npm.
Record changes in `CHANGELOG.md` here, and see the repository's `RELEASE.md`.
`README.md` is the package's page on npm: keep it short, written for its users,
with absolute links, and leave the details to <https://docs.aion.to>.
`DEVELOPMENT.md` is the maintainers' guide: building, releasing and how the
client behaves.

Registry discovery requests `networkTypes: [A2A, AionChat]` in one GraphQL
selection. The server matches either endpoint type and returns each identity
once; the client deduplicates the catalog by identity ID. Workspace selection uses
the current user's home organization and memberships. The catalog is authoritative;
do not append the personal identity from CurrentUser outside that result.

## Inspecting Aion Chat Session Logs

Aion Chat writes operational session logs as JSONL files in the user's config
directory, not in the project directory. These logs are useful when an agent
needs to understand what a previously run Aion Chat session sent, received, or
rendered.

Default log directory:

```sh
~/.config/aion/chat-session-logs/
```

If `XDG_CONFIG_HOME` is set, the directory may instead be:

```sh
$XDG_CONFIG_HOME/aion/chat-session-logs/
```

To list the newest logs:

```sh
ls -t ~/.config/aion/chat-session-logs | head
```

To inspect the most recent log:

```sh
LOG="$(ls -t ~/.config/aion/chat-session-logs/*.jsonl | head -1)"
tail -n 200 "$LOG"
```

Each line is one JSON object. Useful events for reconstructing agent behavior
include:

- `chat.agent_message.rendered`
- `chat.agent_message.stream_replaced`
- `chat.stream_delta.prepared`
- `a2a.stream.event`
- `a2a.response.received`
- `a2a.request.failed`

To search for agent output and stream activity:

```sh
rg "chat.agent_message|a2a.stream.event|a2a.response.received|chat.stream_delta.prepared" "$LOG"
```

If `jq` is available, this filters the most useful entries:

```sh
jq 'select(.event == "a2a.stream.event" or .event == "chat.agent_message.rendered" or .event == "chat.agent_message.stream_replaced")' "$LOG"
```

The active log path is also recorded near startup in the
`chat.session.started` event as `data.logFilePath`.

The bundled chat schema includes `a2aAgentCardUrl` for authorized, route-specific
React client discovery. The terminal client continues to fetch its selected
Agent Card through the existing direct A2A connection.

Connecting to an agent without a context for the current credential scope, or
explicit `/clear`, creates and stores a new context ID before sending a unary
Welcome Message Extension request when the selected card supports it. Welcome
completion is independent of the foreground request. Reconnect and context
restoration reuse the existing ID without another welcome, including after a
failed welcome. Agents without welcome support use the allocated ID on the
first user prompt. Session saves merge messages by ID so concurrent welcomes
cannot erase ordinary replies. Registry histories and selected-agent preferences
are scoped by account, environment, API origin and workspace. Restore only the
validated active context, including its saved transcript. Never substitute the
most recently updated session file or replay its events as live responses.
