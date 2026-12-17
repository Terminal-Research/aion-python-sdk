# Changelog

`@terminal-research/aion` is released together with the Python package
[`aionto-sdk`](https://pypi.org/project/aionto-sdk/), under the same version.

## 0.2.3 (2026-12-17)

### Features

* put the command that fixes a problem on its own indented line in every hint, in the terminal and in the chat; a hint names `aio login` or `/login`, `aio workspace` or `/workspace` by where it is shown ([#264](https://github.com/Terminal-Research/aion-python-sdk/pull/264)) ([9956277d](https://github.com/Terminal-Research/aion-python-sdk/commit/9956277d0765bb64d70db7f4dbcc62c69f375a69))
* name the environment by its address in `aio login`, and always print the link to the sign-in page and to the Aion app ([#264](https://github.com/Terminal-Research/aion-python-sdk/pull/264)) ([9956277d](https://github.com/Terminal-Research/aion-python-sdk/commit/9956277d0765bb64d70db7f4dbcc62c69f375a69))
* attach a file to `aio run` with `--file <path>`, repeatable; the files follow the message text ([#269](https://github.com/Terminal-Research/aion-python-sdk/pull/269)) ([0e06916e](https://github.com/Terminal-Research/aion-python-sdk/commit/0e06916e6bb5b1dbac5e62c3bc0259bc709649fe))

### Bug Fixes

* exit with an error that names `aio run` when `aio chat` has no terminal, as in a pipe or a script; the chat printed an Ink error and exited with 0 ([#264](https://github.com/Terminal-Research/aion-python-sdk/pull/264)) ([9956277d](https://github.com/Terminal-Research/aion-python-sdk/commit/9956277d0765bb64d70db7f4dbcc62c69f375a69))
* attach only a file marked with `#`, as in `#./app.py`, which the `#` file picker now inserts; a path without `#` is sent as text. A marked file that is missing, a folder, larger than 512 KB or binary stops the message with its reason: the chat keeps the draft, `aio run` exits with 1. Any path to an existing file was attached, `.env` included, and the path of a file too large or binary vanished from the text ([#269](https://github.com/Terminal-Research/aion-python-sdk/pull/269)) ([0e06916e](https://github.com/Terminal-Research/aion-python-sdk/commit/0e06916e6bb5b1dbac5e62c3bc0259bc709649fe))
* print the error of an `aio run` that fails before it reaches an agent; the command printed `sonic boom is not ready yet` instead ([#269](https://github.com/Terminal-Research/aion-python-sdk/pull/269)) ([0e06916e](https://github.com/Terminal-Research/aion-python-sdk/commit/0e06916e6bb5b1dbac5e62c3bc0259bc709649fe))
* print A2A JSON in `aio run --response-mode a2a`: a `SendMessageResponse` for a send and a `StreamResponse` per stream event, with proto JSON names such as `"state":"TASK_STATE_FAILED"` and `"parts":[{"text":…}]`; it printed the JS client's objects, with numeric enums and `$case` wrappers ([#284](https://github.com/Terminal-Research/aion-python-sdk/pull/284)) ([f7b1184c](https://github.com/Terminal-Research/aion-python-sdk/commit/f7b1184c5df596dea33520a525c96d50fc24a7ba))
* exit `aio run` with a code that says how the agent's task ended: 0 completed, 1 failed, rejected, canceled or cut off before a final state, with a stderr line that names the task, 3 waiting for input or a sign-in; it exited with 0 whatever the task did ([#283](https://github.com/Terminal-Research/aion-python-sdk/pull/283)) ([64edc62b](https://github.com/Terminal-Research/aion-python-sdk/commit/64edc62b1144070183293567e0a4fc5919a9a6e0))
* exit with 2 on a wrong command line in every command, with the reason and the command that prints the usage on stderr and nothing on stdout, as in `Unknown argument '--bogus'. See the usage with:` and `aio run --help`; `aio` exited with 1 and printed the general help on stdout ([#286](https://github.com/Terminal-Research/aion-python-sdk/pull/286)) ([f38f0ce2](https://github.com/Terminal-Research/aion-python-sdk/commit/f38f0ce2f3b120b30e72d1ca58efba5f135e6bac))
* show the help with `-h` in every command and with `--help` in `aio login`, and the general help with `aio help`; `-h` was an unknown argument in `aio`, `aio chat` and `aio run`, and `aio login --help` an error ([#286](https://github.com/Terminal-Research/aion-python-sdk/pull/286)) ([f38f0ce2](https://github.com/Terminal-Research/aion-python-sdk/commit/f38f0ce2f3b120b30e72d1ca58efba5f135e6bac))

### Documentation

* describe the accepted caller types in the bundled GraphQL schema ([2115c299](https://github.com/Terminal-Research/aion-python-sdk/commit/2115c2999936ad08026a646dfc67fbbe901be3b9))

## 0.2.2 (2026-12-08)

### ⚠ BREAKING CHANGES

* **cli:** use the GraphQL catalog for skill installs, install reports and file upload choices
* remove `--workspace` from chat, run, and skills commands. They use the active login or the workspace that issued the skills API key

### Features

* **cli:** install and update Google Antigravity skills with `--agent antigravity` in project or user scope
* upload a local file to the active workspace or an agent identity with `aio files upload`
* choose a writable same-name file to replace, or keep both copies, when uploading
* list workspaces and switch the active login by name or UUID with `aio workspace` or `/workspace` in chat

### Bug Fixes

* **cli:** renew a rejected sign-in and retry the request once in the same workspace
* infer upload types from the local filename extension and accept an explicit `--media-type`
* distinguish an upload still in progress from a retry with different contents
* check the active login before sending to a hosted agent after a workspace switch in another terminal
* preserve a skill's release pin when another host uses the same installation directory

## 0.2.1 (2026-12-01)

### Features

* offer an update only when the latest release changed the CLI since the installed version, and link to the CLI's changelog at that release
* open the terminal chat with `aio chat`, and send one message and print the reply with `aio run`
* install workspace skills by name or UUID with `aio skills`, choose a publisher when names match, and pin or update releases; the installations are shared with the Python `aion`
* choose a workspace in the chat and in `aio run`, switch it during a chat, and keep saved conversations per workspace
* sign in with `aio login`, keep settings per environment, and point the chat at a custom development API origin
* find A2A agents and Aion Chat agents together, and remember the chosen agent and conversation between sessions
* check npm for a newer version when a chat starts and offer to install it, with its release notes and a choice to skip that version
* clear the conversation with `/clear`, copy the last answer with `/copy`, leave with `/exit`, and mention files with `#`
* delete and move by word as in the shell: Alt+Backspace and Ctrl+W delete the word before the cursor, Alt+D the word after it, and Alt+Left/Right move by word ([#229](https://github.com/Terminal-Research/aion-python-sdk/pull/229))
* show under the composer what Enter does with a command the menu does not list: run it, say how it is called, or say that there is no such command ([#229](https://github.com/Terminal-Research/aion-python-sdk/pull/229))
* recall what was sent before with Up and Down, each entry once where it was last sent; the latest 500 are kept in `~/.config/aion/chat-history.jsonl`, and `AION_CHAT_HISTORY=0` keeps none ([#229](https://github.com/Terminal-Research/aion-python-sdk/pull/229))
* render Markdown in the scrollback, move the cursor in the composer, wrap long lines, and show how long the agent has been working
* stream answers in sections and show the agent's thinking apart from its answer
* send a welcome when a conversation starts in a new context
* talk to agents over A2A 1.0
* write a log of every chat session and run

### Bug Fixes

* keep the saved conversations and the session logs, which hold the chat's messages, readable by their owner alone; a conversation saved before becomes so when it is next saved ([#230](https://github.com/Terminal-Research/aion-python-sdk/pull/230))
* keep the chat from freezing and running out of memory after `/clear` or a change of workspace
* ask to sign in again after an authentication failure
* keep newer skill installations intact during recovery, and finish bulk updates when a skill becomes unavailable
* act on what was typed when a key follows it at once: Enter right after `@agent` could reach the composer as it was before the mention, and neither switch the agent nor stop the reply still running ([#228](https://github.com/Terminal-Research/aion-python-sdk/pull/228))

### Documentation

* describe the commands with examples on the npm page, and leave the details to docs.aion.to

### Miscellaneous Chores

* declare the MIT license in the package manifest, as the repository has it
* run on Ink 8 and React 19.3 ([#228](https://github.com/Terminal-Research/aion-python-sdk/pull/228))

## 0.1.2 (2026-04-21)

First release on npm.
