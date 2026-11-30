# @terminal-research/aion

`aio` is the Aion command line: chat with Aion agents in your terminal, send one
message from a script, and install your workspace's skills for coding agents.
It works with agents hosted on Aion and with any A2A agent you can reach, such
as one you run locally with the Aion Python SDK.

The package is released together with the Python package
[`aionto-sdk`](https://pypi.org/project/aionto-sdk/), under the same version;
`aion chat` there runs the same client.

## Install

You need Node.js 22 or later.

```bash
npm install -g @terminal-research/aion
aio --version
```

## Sign in

```bash
aio login
```

`aio login` opens the Aion sign-in page in your browser and shows a code to
confirm in the terminal. Once you are signed in, `aio chat` and `aio run` reach
the agents of your workspace. Inside the chat, `/login` does the same.

## Chat: `aio chat`

```bash
# Agents of your workspace, and a local agent at http://localhost:8000
aio chat

# One A2A endpoint: an agent or a proxy
aio chat --url http://localhost:8000

# An agent behind a proxy
aio chat --url http://localhost:8000 --agent-id my-agent

# An endpoint that needs credentials
aio chat --url https://agent.example.com --token <token>
aio chat --url https://agent.example.com --header "X-Api-Key=<key>"

# Another workspace
aio chat --workspace "Terminal Research"
```

`--token` and `--header` go only to the `--url` endpoint. `--workspace` selects
the catalog of a workspace you belong to, by name or ID, and does not combine
with `--url`.

In the composer:

| Key or command | What it does |
| --- | --- |
| `@` | Choose an agent. |
| `/` | Open the list of commands. |
| Enter, Shift+Enter | Send the message; insert a new line. |
| Esc | Close the open menu or clear the draft. |
| Ctrl+C | Clear the draft, or exit when it is empty. |
| `/workspace` | Choose the workspace whose agents you browse. |
| `/clear` | Clear the screen and start a new conversation. |
| `/copy` | Copy the last reply to the clipboard. |
| `/request`, `/response` | Send messages streaming or not; show replies as text or as raw A2A. |
| `/exit` | Leave the chat. |

## One message: `aio run`

```bash
aio run --agent @team-agent "Summarize the latest status"

# The message from standard input
cat prompt.txt | aio run --agent @team-agent -

# An explicit endpoint, an agent behind a proxy
aio run --url http://localhost:8000 --agent-id my-agent "Hello"

# Streaming, with the raw A2A events as JSON lines
aio run --agent @team-agent --request-mode streaming-message --response-mode a2a "Hello"
```

`aio run` writes the reply to standard output and progress to standard error,
so it fits in a pipeline. `--agent` takes an agent's handle, display ID,
identity ID or key.

## Skills: `aio skills`

`aio skills` installs skills from your workspace's catalog for Codex, Claude
Code and Deep Agents (`-a codex`, `-a claude-code`, `-a deepagents`, or `-a '*'`
for all three):

```bash
# Into the current project
aio skills install <skill> -a codex -a claude-code

# For your user, in every project
aio skills install <skill> -a claude-code -g

# One exact release, which `skills update` then leaves in place
aio skills install <skill> -a codex --release <release-id>

# Every installed skill, or one of them
aio skills update
aio skills update <skill>
```

Name a skill by its catalog name or ID; when several skills match a name, `aio`
lists them to choose from, and in a script the ID selects one. `--workspace`
selects the workspace by name or ID. The Python package's `aion skills`
installs the same way and shares the record of what is installed.

| Variable | Set it to |
| --- | --- |
| `AION_USER_API_KEY` | A user API key, to install without signing in; select the workspace by ID with `--workspace`. |
| `AION_CODEX_SKILLS_DIR`, `AION_CLAUDE_CODE_SKILLS_DIR`, `AION_DEEPAGENTS_SKILLS_DIR` | A host's skills directory, when it is not the host's default. |

## Updates

When `aio chat` starts, it checks npm for a newer release that changed the
client, links to what changed, and offers to update. Set
`AION_CHAT_UPDATE_CHECK=0` to turn the check off.

## More

`--help` after a command lists its options: `aio --help`, `aio run --help`,
`aio skills --help`. The documentation covers each command in full:

- [Installation](https://docs.aion.to/sdk/typescript/installation)
- [`aio chat`](https://docs.aion.to/sdk/typescript/aion-chat) and the
  [command reference](https://docs.aion.to/sdk/typescript/commands)
- [Aion Chat](https://docs.aion.to/tools/aion-chat): workspaces, sign-in, the
  composer and every option
- [Changelog](https://github.com/Terminal-Research/aion-python-sdk/blob/main/libs/aion-chat-ui/CHANGELOG.md)
