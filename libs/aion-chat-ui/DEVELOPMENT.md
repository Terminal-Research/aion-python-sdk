# Developing aio

This is the maintainers' guide to `libs/aion-chat-ui`, published to npm as
`@terminal-research/aion` with the `aio` and `aion-chat` executables. Its
[README](README.md) is the package's page on npm and stays short; the users'
documentation is on <https://docs.aion.to>, and [AGENTS.md](AGENTS.md) holds the
notes for agents working here.

## Requirements

GraphQL code generation requires Node.js 22.15 or later. Release CI uses 22.23.3.
The published CLI still supports Node.js 22.0 or later.
This package pins `graphql@16.14.2`, the same version as the React chat library
and Aion frontend. Keep these versions aligned when you update GraphQL.
The `graphql-ws` override keeps the generator's transport at the same `6.3.0`
version as those clients.

## Local workflow

```bash
npm install
npm run graphql:codegen
npm run dev -- chat --url http://localhost:8000
```

Run the UI directly from `libs/aion-chat-ui` when you want to work on the Ink/React interface itself. Pass an A2A endpoint with `--url` when you want agent discovery and chat connection.

The GraphQL schema used by this package lives at `src/graphql/chat-client-schema.graphql`. Chat operations live under `src/graphql/operations/`. Skills and Files use the documents in `src/lib/graphql/catalog.ts`. Generated TypeScript operation types live under `src/graphql/generated/`. Regenerate them with `npm run graphql:codegen` after schema or operation changes.

Sync that file manually from the merged Aion API checkout's
`src/main/resources/static/chat-client-schema.graphql`, produced by its
`generateChatClientSchema` exporter. Do not use the full `schema.graphql` or
the separate `sdk-schema.graphql` export. The chat subset contains login,
current-user, identity catalog/detail, health and link preview queries, the
`prepareWorkspaceAuthentication` mutation, and the `a2aRpc` and `conversationUpdates` subscriptions. After syncing, run
`npm run graphql:codegen`, `npm test`, and `npm run prepare:python` to validate
the operations and refresh both CLI bundles. Updating the local schema does
not update a running backend; it must also serve the matching contract.

Use `npm run dev`, not `node src/cli.tsx` or `node src/app.tsx`. The source tree uses TypeScript files with `.js` import specifiers, so it must be run through `tsx` in development or through the built `dist/cli.mjs` bundle.

Set `AION_CHAT_SKIP_UPDATE_CHECK=1` or `AION_CHAT_UPDATE_CHECK=0` to skip the startup update prompt while developing.

To test the integrated Python entrypoint, run `aion chat` from an agent project that uses the local editable `aionto-sdk`. In a source checkout with Node.js 22 or newer on `PATH`, the Python launcher prefers `libs/aion-chat-ui/dist/cli.mjs`, so rebuild after UI changes:

```bash
npm run build
```

Then run `poetry run aion chat` in the agent project. Before building a Python wheel, run `npm run stage:python` to copy the built bundle into the SDK's `src/aion/cli/bin/`.

## Build

```bash
npm run build
npm run compile
npm run stage:python
```

- `npm run build` produces a Node-compatible bundle in `dist/cli.mjs`.
- `npm run compile` additionally produces macOS Bun executables.
- `npm run stage:python` copies available build artifacts into the repository's `src/aion/cli/bin/` for Python packaging.

## Release

The package is released together with the Python package `aionto-sdk`, from
the same commit and under the same version: `make release` in the repository
root publishes both, and there is no release of this package on its own.
[`RELEASE.md`](../../RELEASE.md) describes the procedure, and the changes go
into [`CHANGELOG.md`](CHANGELOG.md) under `## Unreleased`.

A final version goes to the npm dist-tag `latest`, a pre-release to `next`.

From the repository root, a release runs these checks of the package, and a
pull request's `cli` job runs them too:

```bash
make tests-chat
make chat-bundle-check
make chat-pack-check
```

## Behavior

### Hints

A message that tells the reader what to run ends with the command on its own line: the reason, a colon, a blank line,
then each command indented by two spaces (`formatHint` in `src/lib/hints.ts`). The command depends on where the message
is shown, so errors are built with `signInHint`, `workspaceHint` and `newGuestSessionHint` rather than with a fixed
command: in a terminal they name `aio login` or `aio workspace` (`aion chat login`, `aion workspace` when the Python
package started the CLI), inside the chat `/login` or `/workspace`. `cli.tsx` sets the place to the chat just before it
renders the UI; one-shot commands keep the terminal. Where a message is one entry of a list, `hintSummary` keeps only its
reason; the hint itself is shown on its own line elsewhere.

### Chat and agent discovery

```bash
aio chat --url http://localhost:8000
aio chat --agent-id my-agent --url http://localhost:8000
```

When you are signed in, `aio chat` connects to Aion and lists agents in your selected workspace, including agents hosted on Aion.
It also checks `http://localhost:8000` for a local SDK server. Pass `--url` to discover agents only at the specified A2A endpoint.
The endpoint can run the Aion Python SDK or another A2A-compatible implementation.

CLI endpoint auth values such as `--token` and `--header` are sent only to the explicit `--url` source. They are not sent to default localhost discovery or Aion registry-discovered agents.

### Workspaces

Sign in with `aio login` or `/login`. The CLI prints the name of the workspace you signed in to
and saves it as your default. In the shell, list your workspaces or switch your login:

```bash
aio workspace
aio workspace "Personal Workspace"
```

The list shows each workspace's name and Aion UUID and marks the current login. For duplicate names,
pass the UUID from the list. A successful switch sets the default for subsequent chat and skills commands.
The composer switches the same login with its workspace picker:

```text
/workspace
/workspace "Terminal Research"
```

The picker lists your home workspace and current memberships. Names match exactly,
ignoring case and surrounding spaces; use the workspace ID when names are duplicated.
The selected workspace appears above the composer. Use `@` to choose an agent.

On startup, the composer uses the workspace from your login and restores your saved agent there.
For Python, sign in with `/login` inside `aion chat`. Run `aion workspace` in the shell
or use the same picker in chat to switch that login. Python and npm store their logins separately.
If you switch in another terminal while chat is open, use `/workspace` to select the active workspace
before sending another message to a hosted agent.

Headless chat starts a fresh conversation. It looks up hosted agents in the workspace of
the launcher's login. To change that workspace in the standalone CLI before sending a message:

```bash
aio workspace "Terminal Research"
aio run --agent @nflstats "Hello"
```

With `--url`, the client connects directly to that endpoint.

Wait for the current reply and its save to finish before switching workspaces.
Chat accepts one switch at a time through catalog loading, connection and history
restoration. Additional choices and messages are refused, not queued. A failed
membership check keeps the current conversation; a timed-out switch can be retried.

Registry conversations are scoped by account, API origin, workspace and agent.
Returning to one restores its exact saved context and local messages without a new
welcome or reactivating an old task. Missing or damaged local history produces a
notice while keeping the verified context ID. Hosted messages use the account credential for the active workspace.

### Headless run

```bash
aio run --agent @team-agent "Summarize the latest status"
cat prompt.txt | aio run --agent @team-agent -
aio run --url http://localhost:8000 --agent-id demo-agent "Hello"
aio run --agent @team-agent --response-mode a2a "Hello"
```

`aio run` sends one message without opening the terminal UI. It uses the currently selected Aion environment for registry discovery and account-backed access, the same as interactive chat. Use `--agent` to select a discovered agent by handle, display id, identity id, or agent key. Use `--agent-id` with `--url` when you need proxy-aware routing for an explicit A2A endpoint.

By default, headless mode writes the rendered agent response to stdout and progress or diagnostic notices to stderr. `--response-mode a2a` writes the A2A JSON the protocol answers with instead, one compact object per line: an A2A `SendMessageResponse` for `send-message` (`{"task": …}` or `{"message": …}`), and an A2A `StreamResponse` per event for `streaming-message` (`{"task": …}`, `{"statusUpdate": …}`, `{"artifactUpdate": …}` or `{"message": …}`). Fields use their proto JSON names and enum names, and empty fields are left out, so a2a-sdk's `json_format.Parse` reads every line. `src/lib/protocolOutput.ts` serializes them with the `@a2a-js/sdk` types, as the interactive chat's A2A mode does:

```text
{"task":{"id":"t1","contextId":"c1","status":{"state":"TASK_STATE_FAILED","message":{"messageId":"m2","contextId":"c1","taskId":"t1","role":"ROLE_AGENT","parts":[{"text":"The agent stopped on an unexpected error. …"}]}}}}
```

`--request-mode streaming-message` falls back to `send-message` when the selected agent does not advertise streaming support.

The Python package forwards `aion chat run ...` to the same implementation. Headless runs skip the interactive npm update prompt.

The exit code says how the agent's task ended, so a script can tell a failed or waiting run from a
finished one. `src/lib/exitCodes.ts` holds the table; `runHeadless` returns the code for the last
task state the response carried, in both request modes and both response modes:

| Code | When | stderr in message mode |
| --- | --- | --- |
| 0 | The task ended `COMPLETED`, or the agent answered with a message and no task | - |
| 1 | The task ended `FAILED`, `REJECTED` or `CANCELED` | `Task <id> ended failed.` (the state in lower case) |
| 1 | The response ended while the task was `SUBMITTED` or `WORKING` | `Task <id> ended before a final state (working).` |
| 1 | A stream ended with no event at all | `The response ended before the agent answered.` |
| 1 | The CLI could not run: no connection, no agent, not signed in | the error |
| 2 | The command line is wrong: an unknown argument, an option without its value, a value an option does not take, no message | what is wrong, then the command that prints the usage |
| 3 | The task ended `INPUT_REQUIRED` or `AUTH_REQUIRED` | - |

A server of the SDK closes every stream with a final or waiting state, so a stream that stops on
`SUBMITTED` or `WORKING` means the connection broke. A waiting task prints the agent's question to
stdout and nothing to stderr. In `--response-mode a2a` the codes are the same and stderr carries no
line: the JSON already holds the state. `aion chat run` exits with the code of the Node process.

### Help and wrong command lines

`-h` and `--help` print help in every command and exit with 0: `aio run` has its own text, `aio skills`
and `aio files` answer the flag in their own parsers, and `aio`, `aio chat`, `aio login` and
`aio workspace` print the general help, as `aio help` does. `parseCliArgs` only returns the command to run,
`{ kind: "help" }` and `{ kind: "version" }` among them; `cli.tsx` prints and exits. In `aio run`, the word
`help` and everything after `--` are the message: `aio run help` sends `help` to the agent.

A wrong command line is a `CliUsageError` (`src/lib/usageError.ts`), in every command. `cli.tsx` prints its
message on stderr, writes nothing to stdout and exits with 2, `RUN_EXIT_USAGE`; any other error exits with 1.
The message says what is wrong and ends with the command that prints the usage, spelled as the user launched
the CLI (`aio run --help`, or `aion chat run --help` from the Python package):

```text
Unknown argument '--bogus'. See the usage with:

  aio run --help
```

`parseCliArgs` reads nothing but `argv`, so everything it throws becomes a usage error. `aio files` and
`aio skills` check what they can from the arguments alone inside `readArguments`, before they touch a file,
the login or the network; an error after that point - a file that does not exist, a rejected upload, a skill
the catalog does not have - is not a usage error and exits with 1. A message that already ends with the
command that fixes the line, such as the one that asks to quote a workspace name, keeps its own hint.

### Answers, Markdown and scrollback

The final answer uses the latest `aion:assistant-answer` artifact if present,
including an empty or file-only answer. Its own parts replace the current draft.
Only an absent Assistant Answer permits current-turn message text, then
`aion:stream-delta` text as a fallback. Independent prompts and failure messages
remain visible. `--response-mode a2a` preserves the original protocol events.

Interactive agent responses render Markdown with terminal-native styles for
headings, emphasis, block quotes, lists, fenced code, links, and tables. While
a response is streaming, its unfinished line remains literal until a newline
arrives; the complete response is rendered when the stream closes.

The composer uses Aion's primary color for its prompt and displays the
terminal's native cursor at the current insertion point, including when the
draft wraps onto another row. Cursor shape and blinking follow the terminal's
own configuration. Left and Right move by grapheme, Up and Down move between
composer rows while preserving the preferred column, and Home and End move to
the current row boundary. When a suggestion menu is open, Up and Down continue
to navigate that menu.

Finalized transcript entries are emitted to terminal scrollback and removed
from Ink's mutable layout. The current streaming exchange remains dynamic so it
can still be appended to or replaced. `/clear` resets the chat context, requests
that an interactive terminal erase its visible screen and saved scrollback,
then remounts the fresh home screen. Terminal support varies; when honored, the
request clears the terminal's entire buffer, including output from before Aion
Chat started. Non-interactive output and `TERM=dumb` skip the terminal request
but still reset the logical transcript and context.

### Login

```bash
aio login
aion-chat login
```

`aio login` signs you in to Aion so you can use hosted agents in your workspace from `aio chat` or `aio run`. It names the environment by its address (the web app, or the custom development API origin), opens the Aion sign-in page in the default browser and prints the page's link and the user code in the terminal. The link is printed even when the browser command started, because that does not mean the page appeared (SSH, WSL, another window). If your account needs additional setup, the CLI opens the appropriate Aion web app page after sign-in, with its link printed the same way. The Python package runs the same flow as `aion chat login`.

Inside the composer, `/login` is visible in the slash command picker and runs the same login flow.

Signed-in commands renew the saved WorkOS credential after an HTTP 401 and replay the rejected request once in the same
account and workspace. The retry preserves message and operation IDs. An expired sign-in prompts for login, and a
temporary refresh failure reports that the command can be tried again. Skills API keys and direct-agent credentials
have their own authentication. Installation receipts stay queued until Aion acknowledges them.

### Updates

When an interactive chat session starts, `aio chat` checks npm for the latest published version. The package is released with every release of the Python SDK, so a newer version is offered only when it changed the CLI since the installed one: the release that last changed it is `aion.changedIn` in `package.json`. The prompt links to the CLI's changelog at that release and asks whether to update globally, update in the current project, skip once, or skip until the next version. Choosing an update option runs the npm command and exits; start `aio chat` again after the install completes.

### Agent sources and sessions

Agent sources are discovered per selected Aion environment. Every environment includes a default local source at `http://localhost:8000`; this default is silent when no local server is running. When you are logged in, the selected Aion environment can also provide registry-backed agents with an A2A or AionChat distribution for that account. An identity exposed through both types appears once. Passing `--url` limits discovery to that explicit source for the run. Explicit URLs are resolved as a manifest first and then as a direct agent card.

Inside the composer, `/sources` is visible in the slash command picker and lists configured sources, their type, URL, description, and current status.

The chat UI stores source and agent indexes in `chat2.json`. Context session previews are stored separately under the Aion config directory:

```text
~/.config/aion/sessions/<environment>/<agent-key>/<context-id>.json
```

Session files accumulate locally captured A2A `Message` objects, deduplicated by message ID.
They are not a downloaded server archive. Registry context restoration reads the exact active-context
file, never whichever file was updated most recently.

### Environments

```bash
aio environment production
aio environment staging
aio environment development
aio env staging
aion-chat environment staging
aion-chat env development
aio env development http://localhost:8081
aio chat --env development https://dev-api.example.com
aio run --env development https://dev-api.example.com --agent @team-agent "Hello"
```

Environment commands switch the selected Aion service environment used by `aio login`, `/login`, and registry-backed agent discovery. They do not change the A2A endpoint supplied with `--url`.

Inside chat, type `/env development [origin]`. The Python launcher accepts
`aion chat --env development [origin]` and `aion chat run --env development [origin]`.
For example: `aion chat --env development http://localhost:8081`.
The optional URL is an HTTP(S) **API origin**, without a path, credentials, query or fragment.
Custom origins are supported only for development. Without a URL, Chat reuses its saved development
origin, initially `http://localhost:8080`; supply that URL explicitly to reset it. The selection is saved
in `~/.config/aion/chat2.json` (or `$XDG_CONFIG_HOME/aion/chat2.json`). Chat does not use `AION_API_HOST`
to select its control plane.

The selected origin is used for registry discovery, login configuration and guest-session issuance.
Account logins and guest identities are scoped to that origin. Use `/login` or `aio login` to sign in
when selecting a new origin; an existing login is not copied to it. Changing origins retires active
requests and registry context references. Credentials remain restricted to their configured source
origin, including in development.

These commands are intentionally hidden: `aio environment ...`, `aio env ...`, `aion-chat environment ...`, and `aion-chat env ...` do not appear in command-line `--help`, and `/environment` and `/env` do not appear in the composer slash command picker. They are still executable when typed exactly. The `--env` option appears in both interactive and `run` command-line help.

### Skills

Sign in with `aio login`. The installer looks up a UUID directly. For any other
argument, it matches the exact catalog name.
If a name matches several skills, choose from the list of publishers, workspaces
and skill IDs. In scripts, use the skill ID to select a specific match.
During withdrawal, you can still install by exact name or ID until the 72-hour
deadline or earlier deletion, if the skill is enabled and your workspace has access.
The CLI uses the workspace of your login. For unattended use, set
`AION_USER_API_KEY` to a user API key issued by the workspace.

`aio skills install <skill> -a codex -a claude-code` installs the current
release in the project. Deep Agents, Codex and Antigravity share the default
project destination, `.agents/skills`. Antigravity's global destination is
`~/.gemini/config/skills`. Select `--agent antigravity` explicitly on a fresh
machine. The picker suggests it when its user skills directory, an Antigravity
configuration directory, or its configured skills override exists.
Use `-g` for user scope or `--copy` for independent host directories.
Set `AION_CODEX_SKILLS_DIR`, `AION_CLAUDE_CODE_SKILLS_DIR`,
`AION_DEEPAGENTS_SKILLS_DIR`, or `AION_ANTIGRAVITY_SKILLS_DIR` for a host with
a custom skills directory.

The ZIP contains a root `SKILL.md` and the package's relative paths. The CLI
checks the archive and each member against the release manifest before it
replaces any destination. Project records live in `.aion/skills`. User
records live in the `aion/skills` directory under `XDG_STATE_HOME` or
`~/.local/state`. Both clients read the same `installations.json`. Format 2
records the installed release, optional pin and hosts once per destination.
On first use, the CLI combines format 1 host rows for the same directory
and skill name. Update both clients if they share this registry.

Use `skills update` to replace managed copies, including local edits. An
occupied path for a different or unknown skill requires `--force`. Install
with `--release <id>` to pin the release. Adding a host to a pinned
destination keeps its release. An ordinary update skips that destination.
A successful `skills update --force` advances the pin to the latest release.
When a skill has been deleted or its access has been revoked, a bulk update
keeps its local copy, updates the other available skills, and exits with an
error listing the skipped skills.

Each successful install or upgrade reports one installation per skill and
release across its selected hosts. If Aion cannot accept the report, the
local files remain available. A later skills command retries the report
with the same account and workspace.

### Credential integration

`SourceCredentials` is the shared fetch boundary for discovery, interactive
connections and headless requests. It pins each credential to the configured
source origin and refuses redirects. The registry keeps account authentication;
direct sources without explicit credentials use `AnonymousSession`. A refused
credential destination reports the source name, the requested origin and the
source's trusted origin, without including URL user information, paths or query
strings. It does not ask the user to log in again or trigger token refresh. The
source origin includes its scheme, host and port; development uses the same
check as staging and production. Guest
lifecycle and keychain records are separate from WorkOS refresh tokens. The
Python helper exposes `get-session` and `set-session` using `sessionKey` and
`session`, never the account `refreshToken` field.

Guest records use the versioned scope from the caller-authentication spec:
control-plane API URL, environment, stable source key and destination origin.
`credentialScope` in the agent index is a non-secret local-history discriminator,
not an authorization assertion. It prevents a replacement guest or different
account from restoring an old active context. Verified legacy registry history can
be copied into the same account's home workspace scope.
Legacy history is never adopted into a team workspace based on an agent handle.

See [Authentication And Guest Sessions](https://docs.aion.to/tools/aion-chat#authentication-and-guest-sessions)
for user-facing behavior. Client tests use controlled receivers and fake
keychains; they do not establish server-side token verification or ownership
enforcement. Those are implemented separately in the SDK runtime phase.
