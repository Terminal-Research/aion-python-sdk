# @terminal-research/aion

[![npm](https://img.shields.io/npm/v/@terminal-research/aion)](https://www.npmjs.com/package/@terminal-research/aion)
[![node](https://img.shields.io/node/v/@terminal-research/aion)](https://nodejs.org)

`aio` is the terminal client for Aion agents: chat with them, call them from
scripts, and install your workspace's skills for coding agents. It works with
agents hosted on Aion and with any A2A agent, such as one you run locally with
the Aion Python SDK.

```bash
npm install -g @terminal-research/aion
```

Requires Node.js 22 or later.

| Command | What for |
| --- | --- |
| [`aio login`](https://docs.aion.to/sdk/typescript/commands/login) | Sign in to Aion. |
| [`aio workspace [name or UUID]`](https://docs.aion.to/sdk/typescript/commands/workspace) | List workspaces or switch your active login. |
| [`aio chat`](https://docs.aion.to/sdk/typescript/aion-chat) | Chat with an agent in the terminal. |
| [`aio run`](https://docs.aion.to/sdk/typescript/commands/run) | Send one message and print the reply. |
| [`aio skills`](https://docs.aion.to/sdk/typescript/commands/skills) | Install and update skills for coding agents. |
| [`aio files upload PATH`](https://docs.aion.to/sdk/typescript/commands/files) | Upload a file to your active workspace. |

## Chat with your workspace's agents

```bash
aio login
aio chat
```

Type `@` to choose an agent, `#` to
[attach a file](https://docs.aion.to/tools/aion-chat#attach-a-file), and `/` for
commands such as `/workspace` and `/clear`. Up and Down recall the messages and
commands you sent before, in any chat.

```bash
aio workspace                      # list workspaces and show the active login
aio workspace "Terminal Research"   # switch the active login
```

Use the UUID from the list when several workspaces have the same name. Inside
chat, `/workspace` switches the same login. The Python CLI uses `aion workspace`
and keeps its own login. If you switch in another terminal, select the active
workspace with `/workspace` before sending another message from an open chat.

## Try an agent you run locally

Start the Aion Python SDK server in your agent project, then open the chat in
another terminal:

```bash
aion serve   # prints the address it serves at, http://localhost:8000 by default
aio chat     # lists them, and your workspace's agents once you are signed in
```

To talk to one endpoint only:

```bash
aio chat --url http://localhost:8001                       # an agent or a proxy on another port
aio chat --url http://localhost:8000 --agent-id my-agent   # one agent behind the proxy
aio chat --url https://agent.example.com --token <token>   # an endpoint with a bearer token
```

## Call an agent from a script

```bash
aio run --agent @team-agent "Summarize the latest status"
cat prompt.txt | aio run --agent @team-agent -
aio run --agent @team-agent --response-mode a2a "Hello"    # A2A JSON
```

The reply goes to standard output and progress to standard error.
With `--response-mode a2a`, standard output is A2A JSON, one object per line: a `SendMessageResponse`, or a
`StreamResponse` per event with `--request-mode streaming-message`; see
[A2A output](https://docs.aion.to/sdk/typescript/commands/run#a2a-output).

The exit code says how the agent's task ended: `0` when it completed or the
agent answered with a message. The other codes are under
[exit codes](https://docs.aion.to/sdk/typescript/commands/run#exit-codes).

## Add skills to Codex, Claude Code, Deep Agents or Google Antigravity

```bash
aio skills install <skill> -a codex -a claude-code   # into the current project
aio skills install <skill> -a claude-code -g         # for your user
aio skills install <skill> -a antigravity -g         # into ~/.gemini/config/skills/
aio skills update                                    # update the installed skills
```

Name a skill by its catalog name or ID.

| Variable | Effect |
| --- | --- |
| `AION_USER_API_KEY` | Lets `aio skills` install from the workspace that issued the key. |
| `AION_CODEX_SKILLS_DIR`, `AION_CLAUDE_CODE_SKILLS_DIR`, `AION_DEEPAGENTS_SKILLS_DIR` | Install a host's skills into another directory. |
| `AION_ANTIGRAVITY_SKILLS_DIR` | Override Antigravity's skills directory for project or global installs. |

## Documentation

Every command and option is on [docs.aion.to](https://docs.aion.to/sdk/typescript);
`aio --help`, `aio run --help` and `aio skills --help` list them in the terminal.
The other environment variables are described with what they change: the
[update check](https://docs.aion.to/sdk/typescript/installation#updates) and the
[input history](https://docs.aion.to/tools/aion-chat#composer-controls).
Changes are in the [changelog](https://github.com/Terminal-Research/aion-python-sdk/blob/main/libs/aion-chat-ui/CHANGELOG.md).
