# @terminal-research/aion

`aio` is the Aion command line: chat with Aion agents in your terminal, send one
message from a script, and install your workspace's skills for coding agents.

It is released together with the Python package
[`aionto-sdk`](https://pypi.org/project/aionto-sdk/), under the same version;
`aion chat` there runs the same client.

## Install

You need Node.js 22 or later.

```bash
npm install -g @terminal-research/aion
aio login
aio chat
```

## Commands

| Command | What it does |
| --- | --- |
| `aio login` | Signs you in to Aion, so `aio chat` and `aio run` reach the agents of your workspace. |
| `aio chat` | Opens the chat in your terminal. Type `@` to choose an agent; pass `--url` to connect to one A2A endpoint. |
| `aio run --agent @team-agent "Hello"` | Sends one message and prints the reply. `-` in place of the message reads it from standard input. |
| `aio skills install <skill> -a codex` | Installs a skill from your workspace's catalog for a coding agent. |

`--help` after a command lists its options: `aio --help`, `aio run --help`,
`aio skills --help`.

## Skills

`aio skills` installs skills from your Aion workspace's catalog for Codex, Claude
Code and Deep Agents (`-a codex`, `-a claude-code`, `-a deepagents`, or `-a '*'`
for all three):

```bash
aio skills install <skill> -a codex -a claude-code
aio skills update
```

Name a skill by its catalog name or ID; when several skills match a name, `aio`
lists them to choose from, and in a script the ID selects one. A skill goes into
the current project, or for your user with `-g`. `--workspace` selects the
workspace by name or ID, and `--release <id>` pins a release that `skills update`
leaves in place. The Python package's `aion skills` installs the same way and
shares the record of what is installed.

| Variable | Set it to |
| --- | --- |
| `AION_USER_API_KEY` | A user API key, to install without signing in; select the workspace by ID with `--workspace`. |
| `AION_CODEX_SKILLS_DIR`, `AION_CLAUDE_CODE_SKILLS_DIR`, `AION_DEEPAGENTS_SKILLS_DIR` | A host's skills directory, when it is not the host's default. |

## Documentation

- [Installation](https://docs.aion.to/sdk/typescript/installation), including how
  `aio` offers updates
- [`aio chat`](https://docs.aion.to/sdk/typescript/aion-chat) and the
  [command reference](https://docs.aion.to/sdk/typescript/commands)
- [Aion Chat](https://docs.aion.to/tools/aion-chat): workspaces, sign-in and the
  composer
- [Changelog](https://github.com/Terminal-Research/aion-python-sdk/blob/main/libs/aion-chat-ui/CHANGELOG.md)
