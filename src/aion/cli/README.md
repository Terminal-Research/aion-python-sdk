# aion.cli

Command-line interface for the Aion Python SDK — the `aion` console script.

Always installed: it is part of the base `pip install aionto-sdk`, so `aion`
and `aion chat` work without any extra. `aion serve` needs the server behind
it and names the agent server extras when it is missing.

Every command prints its usage with `--help` or `-h`: `aion -h`, `aion serve -h`,
`aion chat run -h`. `aion files` and `aion skills` pass the option to the Node
client, which prints the usage of its own command.

`aion chat`, `aion chat run`, `aion chat login`, `aion workspace`, `aion files`
and `aion skills` run the Node client bundled in the package (`aion.cli.bin`),
which needs Node.js 22 or newer on `PATH`. The launcher asks `node` for its
version before it starts the client, and a machine that cannot run it gets one
error line that names the command and the cause, with exit code 1:

```text
Error: aion chat needs Node.js 22 or newer on PATH; none was found.
Error: aion chat needs Node.js 22 or newer; node on PATH is v20.17.0.
```

A packaged binary of the client, when the package holds one for the platform,
runs without Node.js. In a source checkout whose bundle was never built, the
error names the command that builds it, `npm run prepare:python` in
`libs/aion-chat-ui`.

## Commands

### `aion workspace`

Sign in first with `aion chat login`. Run `aion workspace` to list workspace names and UUIDs.
Use `aion workspace "Terminal Research"` to switch, or pass the UUID if names overlap.
The `/workspace` picker switches the same Python login. Hosted chat, file uploads and signed-in Skills requests use that workspace.
The standalone npm CLI keeps its own login.

### `aion files upload`

`aion files upload ./stats.csv` creates a workspace-owned file and prints its
protected version URL. Use `--file-name reports/sales/stats.csv` to choose a
folder or `--agent-identity-id UUID` to assign the file to an agent identity.
The local filename extension determines the MIME type. If the extension is missing or unknown,
the command warns and uses `application/octet-stream`. Use `--media-type` to specify the type.
If the same owner has a writable file at that path, choose the copy to replace or keep both.
Use `--replace FILE_ID` or `--keep-both` in scripts. A replacement keeps the existing expiry.
Run `aion files upload --help` for tags, retention and output options.
If an upload is still in progress, wait and retry with the printed operation ID and expiry.
Retry a completed upload with its original bytes. Changed contents return HTTP 409.

### `aion skills`

`aion skills install <skill> --agent codex` installs a workspace catalog
release in the current project. For Google Antigravity, use `--agent antigravity`
to install in `.agents/skills/`, or add `--global` to install in
`~/.gemini/config/skills/`. Use `aion skills update` to update installed
releases. The command uses your active Python login's workspace. If you set `AION_USER_API_KEY`,
it uses the workspace that issued the key. Python uses the same verified archive installer and records as
the standalone npm CLI. See [`aion skills`](https://docs.aion.to/sdk/python/commands/skills) for every option.

### `aion serve`

Starts all configured AION agents and a proxy server that wraps them with the A2A (Agent-to-Agent) protocol.

**Usage:**

```bash
poetry run aion serve [OPTIONS]
```

**Description:**
This command reads your `aion.yaml` configuration and launches all configured AION Agent API servers. The system automatically runs multiple agents simultaneously and includes a proxy server for unified access. Ports are assigned automatically unless explicitly specified. Each agent server provides HTTP endpoints for interacting with your configured agents.

**Options:**

* `--port INTEGER` - Port for the proxy server (if not specified, will auto-find starting from 8000)
* `--port-range-start INTEGER` - Starting port of the range for proxy and agents (default: proxy_port + 1 if proxy specified, else 8000)
* `--port-range-end INTEGER` - Ending port of the range for proxy and agents (default: port_range_start + 1000)
* `--startup-timeout INTEGER` - Timeout in seconds to wait for startup confirmation from agents and proxy (0 to skip, default: 30)

For an Aion Remote deployment, sync the project in Composer. Open **Info**,
select **Generate** under **Client Credentials**, save `AION_CLIENT_ID` and
`AION_CLIENT_SECRET` in `.env`, and start or restart `aion serve`. The SDK
registers the version on startup and connects after registration succeeds.
The SDK retries transient failures and warns if registration remains pending
after a minute. A refusal stops retries immediately.

Without the pair, local serving continues. The SDK skips automatic registration
and the platform connection. It cannot authenticate to the Aion API as the
version or automatically associate local logs with it. Public declarations and
health checks remain available. Managed agent invocations require the server
to run with the version's client ID.

**Configuration Requirements:**
- At least one agent must be configured in your `aion.yaml` file
- Proxy server is started automatically

**Authorization:**
Every request to an agent needs a verified caller, usually `Authorization: Bearer <token>`; without one the answer is `401`. Only the agent card, health and configuration endpoints (and the proxy's manifest and health) are open without a token; routes an application registers through `AppRegistry` follow its own policy. A server deployed by the Aion platform (`DEPLOYMENT_ID` set), or one with `AION_REQUIRE_INVOCATION_AUTH=true`, accepts only the invocation tokens Aion issues for its `AION_CLIENT_ID`. Anywhere else it accepts anonymous session tokens, invocation tokens when `AION_CLIENT_ID` is set, and the user the application's own authentication middleware installed. Both are verified with the key Aion publishes at `AION_API_HOST`; until it loads, requests are answered `503`. There is no `/docs` or `/redoc`.

**Examples:**

```bash
# Start with automatic port assignment (default)
poetry run aion serve

# Start proxy on specific port, agents will use ports starting from 10001
poetry run aion serve --port 10000

# Start with custom port range for all services
poetry run aion serve --port-range-start 8000 --port-range-end 9000

# Start proxy on port 7000, agents starting from 7001
poetry run aion serve --port 7000 --port-range-start 7001

# Specify only the port range (proxy will auto-find within the range)
poetry run aion serve --port-range-start 8000 --port-range-end 8100

# Skip startup confirmation check (faster startup, useful for development)
poetry run aion serve --startup-timeout 0

# Increase timeout for slow systems or large agents
poetry run aion serve --startup-timeout 60
```

**Welcome Message:**
Upon successful startup, the system displays a welcome message with ASCII art and lists all available endpoints:

```
Welcome to
╔═╗╦╔═╗╔╗╔  ╔═╗╔═╗╔═╗╔╗╔╔╦╗  ╔═╗╔═╗╦
╠═╣║║ ║║║║  ╠═╣║ ╦║╣ ║║║ ║   ╠═╣╠═╝║
╩ ╩╩╚═╝╝╚╝  ╩ ╩╚═╝╚═╝╝╚╝ ╩   ╩ ╩╩  ╩
- Proxy API: http://localhost:{proxy_port}
- Agents:
  * agent-id:
    - Card: http://localhost:{agent_port}/.well-known/agent-card.json
    - Card (Proxy): http://localhost:{proxy_port}/agents/agent-id/.well-known/agent-card.json
    - RPC: http://localhost:{agent_port}
    - RPC (Proxy): http://localhost:{proxy_port}/agents/agent-id/
```



**Server Endpoints:**
The system provides multiple access methods for each agent:

**Proxy Server Access:**
* **Proxy API Base:** `http://localhost:{proxy_port}` (automatically assigned or specified with `--port`)
* **Proxy Manifest:** `http://localhost:{proxy_port}/.well-known/manifest.json`
* **Agent RPC (via Proxy):** `http://localhost:{proxy_port}/agents/{agent_id}/`
* **Agent Card (via Proxy):** `http://localhost:{proxy_port}/agents/{agent_id}/.well-known/agent-card.json`
* **Agent Configuration (via Proxy):** `http://localhost:{proxy_port}/agents/{agent_id}/.well-known/configuration.json`

**Direct Agent Access:**
* **Agent RPC (Direct):** `http://{agent_host}:{agent_port}`
* **Agent Card (Direct):** `http://{agent_host}:{agent_port}/.well-known/agent-card.json`
* **Agent Configuration (Direct):** `http://{agent_host}:{agent_port}/.well-known/configuration.json`

Each configured agent will display both direct and proxy endpoints in the welcome message upon startup.

An agent id that a URL cannot carry as it is, such as `Sales Agent`, is percent-encoded in every proxy address: `/agents/Sales%20Agent`.

The agent card gives clients the address for their requests. With `AION_PUBLIC_URL` set to the proxy's public address, such as `https://agents.example.com`, every agent's card gives `https://agents.example.com/agents/{agent_id}`, so a client that found the agent from outside reaches it through the proxy. The agent ports are assigned anew at every start, so an agent is reachable from outside only through the proxy. Without the variable the card gives the direct address, `http://0.0.0.0:{agent_port}`, which works only on the same machine.

---

### `aion chat`

Launches an interactive chat interface to test and communicate with your agents in real-time.

**Usage:**

```bash
poetry run aion chat [OPTIONS]
```

**Description:**
Connects to a running A2A server and provides an interactive Ink-based chat UI. Supports agent discovery via proxy, bearer token auth, push notifications, and custom headers.

**Options:**

* `--url, --host, -u TEXT` - Agent or proxy URL to connect to (default: `http://localhost:8000`)
* `--agent-id TEXT` - Agent identifier for proxy-aware routing
* `--token TEXT` - Bearer token for authenticated A2A endpoints
* `--header TEXT` - Custom HTTP header in `key=value` format (can be repeated)
* `--push-notifications / --no-push-notifications` - Enable the local push notification receiver (default: `--no-push-notifications`)
* `--push-receiver TEXT` - Push notification receiver URL (default: `http://localhost:5000`)

**Examples:**

```bash
# Start basic chat session
poetry run aion chat

# Chat with custom agent URL
poetry run aion chat --url http://localhost:8080

# Chat via proxy with specific agent
poetry run aion chat --url http://localhost:8000 --agent-id hello-world

# Chat with bearer token auth
poetry run aion chat --token mytoken

# Chat with custom headers
poetry run aion chat --header "X-Custom-Header=value" --header "Authorization=Bearer token"

# Chat with push notifications enabled
poetry run aion chat --push-notifications --push-receiver http://localhost:3000

# Complex example with multiple options
poetry run aion chat \
  --url http://localhost:8000 \
  --agent-id hello-world \
  --token mytoken \
  --push-notifications \
  --header "X-Client=aionto-sdk"
```

**Sign-in:**
`aion chat login` signs in to Aion in the browser; with `--env` it selects that environment first.
`/login` inside the chat signs in to the same login. Hosted chat, `aion chat run`, `aion workspace`, file uploads and
signed-in Skills requests use it; `aion serve`, `aion validate` and `aion logs` use `AION_CLIENT_ID` and
`AION_CLIENT_SECRET` instead.

**Headless run:**
`aion chat run [OPTIONS] [MESSAGE]` sends one message without the terminal UI, through the same Node client as
`aio run`, and exits with its code, which says how the agent's task ended:

* `0` - the task completed, or the agent answered with a message
* `1` - the task failed, was rejected or canceled, or the response ended before a final state (the connection
  broke); in message mode stderr names it, as in `Task <id> ended failed.`. Also when the command cannot run
* `2` - the command line is wrong: an unknown option, an option without its value, a value an option does not
  take, no message. stdout stays empty, and stderr says what is wrong and names the command that prints the
  usage
* `3` - the task waits for an answer or a sign-in (`INPUT_REQUIRED`, `AUTH_REQUIRED`)

`--response-mode a2a` exits with the same codes and writes no stderr line. Its stdout is the A2A JSON the protocol
answers with, one compact object per line: an A2A `SendMessageResponse` for a send (`{"task": …}` or
`{"message": …}`), an A2A `StreamResponse` per event with `--request-mode streaming-message` (`{"task": …}`,
`{"statusUpdate": …}`, `{"artifactUpdate": …}`, `{"message": …}`), with enum names such as `"TASK_STATE_FAILED"`
and `"ROLE_AGENT"`; a2a-sdk reads each line with `json_format.Parse`:

```text
{"statusUpdate":{"taskId":"t1","contextId":"c1","status":{"state":"TASK_STATE_INPUT_REQUIRED","message":{"messageId":"m2","role":"ROLE_AGENT","parts":[{"text":"Which account?"}]}}}}
```

A wrong command line is answered before anything is sent. Click checks the options of `aion chat run` first
and refuses an unknown option or a value outside an option's choices with its own `Usage:` and `Error:` lines
on stderr. What only the Node client can tell, it answers with the same code:

```text
$ aion chat run --agent @team-agent
Missing message for run command. See the usage with:

  aion chat run --help
```

`aion files` and `aion skills` pass their arguments to the Node client as they are, so every wrong command
line of theirs is answered this way, with exit code `2`: `aion skills bogus` names `aion skills --help`.

`aion chat run --help` lists the options.

**Push Notifications:**
When enabled, the chat interface can receive real-time notifications from the agent. Ensure your push receiver service is running on the specified URL.

**Agent ID:**
Specifies which agent to interact with when multiple agents are available via a proxy server.

---

### `aion validate`

Checks the agents of `aion.yaml` before a deployment, so a configuration the
platform would refuse fails here rather than at startup. It reads `aion.yaml`
with the reader `aion serve` uses and reports what `aion serve` would refuse.
It then builds what a deployment publishes for its registration - the manifest,
and each agent's Agent Card and `configuration.json` - from `aion.yaml` alone,
without importing agent code, and asks the control plane's
`validateAgentRegistration` query whether it would register them. Asking the
platform needs `AION_CLIENT_ID` and `AION_CLIENT_SECRET`; `--local` skips it.

As in `aion serve`, a missing required key or a wrong value in `aion.yaml` is
an error, and a key this SDK version does not support is only a warning.
It prints one line per issue and exits with 1 when there is one, and with 0
when there is none. A failure to ask the platform - credentials it refuses,
the platform not answering - ends the command with its reason and exit
code 1 too.

**Usage:**

```bash
poetry run aion validate [OPTIONS]
```

**Options:**

* `--local` - Check `aion.yaml` only, without asking the platform; no credentials needed.
* `--version-id TEXT` - Compare the agents with those a deployment version registered. Without it they are checked as
  a first deployment.
* `--json` - Print `{"valid": ..., "issues": [{"field", "message", "behaviorKey"}], "warnings": [...]}`, the
  platform's shape with the warnings beside it. An issue in `aion.yaml` itself has the field `aion.yaml`.

**Examples:**

```bash
# Check before deploying, in CI or locally
poetry run aion validate

# Check aion.yaml without credentials
poetry run aion validate --local
```

---

### `aion logs`

Tails logs for the deployment version authenticated by the configured Aion
client credentials. The backend derives the version from the JWT, so this
command does not require a version ID or organization ID.

It needs `AION_CLIENT_ID` and `AION_CLIENT_SECRET`, the credentials of the
deployment whose logs it reads. Without both it asks nothing of the platform
and ends with one error line and exit code 1:

```text
Error: aion logs needs AION_CLIENT_ID and AION_CLIENT_SECRET, the credentials of the deployment whose logs it reads.
```

The command is a tail: it prints an event when the platform delivers one and
runs until it is interrupted. Before it subscribes, it says on stderr since
when it waits:

```text
Waiting for logs since 2026-12-16T10:15:00Z. Press Ctrl+C to stop.
```

stdout carries log lines only, so `aion logs > version.log` and a pipe get
nothing else.

**Usage:**

```bash
poetry run aion logs [OPTIONS]
```

**Options:**

* `--since TEXT` - RFC 3339/ISO-8601 lower bound for log events. Defaults to the current UTC time.
* `--properties` - Append structured log properties as `key=value` pairs.

**Examples:**

```bash
# Tail logs from now
poetry run aion logs

# Tail logs from a specific UTC timestamp
poetry run aion logs --since 2026-05-14T15:00:00Z

# Include structured properties
poetry run aion logs --properties
```

---

### `aion db migrate` and `aion db check`

Apply or check the migrations of the PostgreSQL database at `POSTGRES_URL`:
the SDK's tables, then those of every installed framework (LangGraph's
checkpoints, ADK's sessions). Frameworks come from the installed extras; no
agent code runs, and `aion.yaml` is not read.

Every `aion db` command works in the schemas `POSTGRES_SCHEMA_PREFIX` names,
as the servers do: `aion`, `aion_langgraph` and `aion_adk` without it,
`support_aion`, `support_aion_langgraph` and `support_aion_adk` with `support`. Both commands
print the schemas they work in. `aion db migrate` creates missing schemas.
If PostgreSQL denies an operation, the command names the affected schema.
For a missing schema, it prints the `CREATE SCHEMA` command an administrator
can run.

`aion db migrate` is safe to run while servers start. It checks each schema
independently and skips migrations for current SDK and LangGraph schemas.
Google ADK still runs setup because its check covers only part of its tables.

`aion db check` prints one line per set of tables without changing the
database. It exits non-zero when the database is behind this SDK version.
It reports and accepts migrations from a newer SDK version.

**Usage:**

```bash
poetry run aion db migrate
poetry run aion db check
```

## Configuration

The CLI reads configuration from your `aion.yaml` file. The configuration must include:

**Required:**
- At least one agent configuration

**Optional:**
- Proxy server configuration for unified agent access

Ensure your project is properly configured before running the server command.

## Multi-Agent Architecture

The AION CLI supports running multiple agents simultaneously:

- Each agent runs in its own process
- Ports are assigned automatically or can be specified via CLI options
- Proxy server provides unified access to all agents
- The agents start side by side, and `aion serve` serves only when every agent
  of `aion.yaml` started: an agent that does not start ends the command with
  `Agent '<id>' did not start: <reason>` (one line per agent when several fail)
- An agent that stops while serving is started again on the same port, after
  a pause of 1 s that doubles with each restart in a row, up to 60 s; an agent
  that served for 60 s starts over from 1 s. Each stop and each attempt is
  logged as a warning (`Agent '<id>' stopped (exit code <n>); restarting it in
  <s> s`). Requests that reach the agent meanwhile wait for the new process.
  A proxy that stops is started again at once. The processes are checked
  every second
- System monitors all processes and provides graceful shutdown: on SIGINT or
  SIGTERM every agent is asked to stop at once and given its own shutdown
  budget, `AION_SHUTDOWN_TIMEOUT` (seconds, default 25), before what is
  still running is killed. Set it a few seconds below the stop timeout of
  the platform running `aion serve` (Kubernetes
  `terminationGracePeriodSeconds`, `docker stop -t`); a value that is not a
  positive number stops `aion serve` at startup

## Port Assignment Strategy

The system uses intelligent port assignment:

**Default Behavior (no options specified):**
- Proxy port: Auto-find starting from 8000
- Agent ports: Auto-find starting from 8000, within range 8000-9000

**With `--port` specified:**
- Proxy port: Uses specified port
- Agent ports: Auto-find starting from `proxy_port + 1`

**With `--port-range-start` and `--port-range-end`:**
- All ports (proxy and agents) are found within the specified range
- Proxy searches first, then agents use remaining ports

**Examples:**
```bash
# Default: proxy and agents start searching from 8000
aion serve

# Proxy on 10000, agents from 10001+
aion serve --port 10000

# All services between 7000-7100
aion serve --port-range-start 7000 --port-range-end 7100

# Proxy on 5000, agents between 8000-9000
aion serve --port 5000 --port-range-start 8000 --port-range-end 9000
```

## Troubleshooting

**Server won't start:**

* Ensure an agent server extra is installed (`pip install "aionto-sdk[langgraph-server]"` or `pip install "aionto-sdk[adk-server]"`) — `aion serve` names both when neither is
* Check that your `aion.yaml` configuration is valid and contains at least one agent
* Verify that ports in the specified range are available
* Try specifying a different port range with `--port-range-start` and `--port-range-end`
* Check logs for specific agent startup failures

**Startup confirmation errors:**

* If an agent "did not confirm its startup within 30s", try increasing the timeout: `--startup-timeout 60`
* For slow systems or complex agents, use a higher timeout value
* To skip the confirmation check entirely (faster but less reliable): `--startup-timeout 0`
* Note: Skipping confirmation means the CLI won't verify that agents are actually ready to accept requests

**Chat connection issues:**

* Ensure the proxy server is running
* Verify the proxy URL is correct (check the welcome message for the actual port)
* Check authentication token if required
* If using `--agent-id`, ensure the agent ID exists in your configuration

**Port conflicts:**

* If default ports (8000-9000) are busy, specify a custom range
* Use `--port` to set a specific proxy port
* The system will automatically skip occupied ports within the range
* Check system logs to see which ports were assigned
