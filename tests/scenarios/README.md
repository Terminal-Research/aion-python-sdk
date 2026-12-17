# Scenario tests

Unit and integration tests check the parts of the SDK. The scenarios here
check the whole thing: they start a real `aion serve`, talk to the agents
through the proxy with an ordinary A2A client, and assert on what comes back
over the wire. Nothing is mocked, and the harness imports nothing from `aion`
— if a scenario fails, a user of the SDK would have seen the same thing.

No model is ever called: every answer an agent gives here is deterministic,
and the scenarios never touch the Aion platform.

They are a third suite, not part of `make tests-unit`. Every item under this
directory carries the `scenario` marker — the root `tests/conftest.py` puts it
on by directory, so a new module cannot forget it. `make tests-full` runs all
three scenario groups after unit and integration tests. Run relevant scenarios
when a change touches what goes over the wire; `make tests-scenarios-dist`
also checks the built wheel before release.

[SCENARIOS.md](SCENARIOS.md) lists every scenario, what it checks, which
command and deployment it drives, and what happens to it on each framework. It
is generated from the tests and the registries, so it is read, not maintained:
`make scenarios-matrix` rewrites it, and CI fails when it is stale.

## Layout

```
commands.py     the command contract: what to send, what comes back
extensions.py   the two extension URIs this suite owns, and why it owns them
toolkits.py     the scripted toolkit's deployment, and sending its scripts and reading its report
frameworks.py   the frameworks under test, and what each cannot do
harness/        serve, client, recorder, shape, pg, and the payload builders
agents/         one agent package per framework, all answering commands.py,
                one native agent per framework, answering native_script.py,
                and an agent per shape that takes its own road through an
                adapter: a prebuilt agent, a graph around a subgraph, an
                agent from an async factory, a router with sub-agents
configs/        aion.yaml templates, one per deployment variant
core/           the scenarios, run for every framework
persistence/    the scenarios that need a database under the server
distributed/    the scenarios that need two servers over one database
native/         the framework's own path: a native agent instead of the contract
```

An agent never imports the harness or the tests. The direction is one way:
tests and agents both read `commands.py` and `extensions.py`.

## The native agents

The agents under `agents/*_core` answer through the Aion authoring API - the
thread, the emitter, the inbox - because that is what makes the command
contract deterministic. A real agent does not: it is a model, some tools and
the framework's own loop, and its answer is whatever the framework produced.
`native/` is where that path is checked. Its agents - `langgraph_native`, a
`StateGraph` with a model node and the prebuilt `ToolNode`, and `adk_native`,
an `LlmAgent` with function tools - use nothing of Aion's. The one thing they
cannot have is a real model, so the model is `agents/native_script.py`
behind each framework's model interface, deciding from the latest user
message.

They are in `frameworks.NATIVE_AGENTS` rather than `FRAMEWORKS`, under the
same names, so `FRAMEWORK=` selects them the same way while the matrix does
not hold them to the command contract. A feature one framework has and the
other does not is a `@pytest.mark.capability(key)` with its reason in
`NATIVE_UNSUPPORTED`. `native/` scenarios that need a database carry the
`persistence` or `distributed` marker as well and run with those groups.

A guarantee of an adapter counts as checked when a native scenario asserts
it, not only a scenario on a contract agent.

## Running

From the repository root, like every other target:

```bash
make tests-scenarios                       # everything except persistence and distributed
make tests-scenarios TAGS=smoke            # one suite
make tests-scenarios TAGS="daemon events"  # several suites (any of them)
make tests-scenarios FRAMEWORK=langgraph   # one framework
make tests-scenarios ARGS="-x -vv"         # straight through to pytest
make tests-scenarios-persistence           # persistence, against a real database
make tests-scenarios-distributed           # two servers over one real database
make tests-scenarios-dist                  # against the built wheel, in a clean venv
make scenarios-matrix                      # rewrite SCENARIOS.md
```

`make tests-scenarios-persistence` runs the scenarios under `persistence/`,
which restart a server and ask what became of the tasks it was holding, once
per framework. Its migration scenarios each create an empty database of their
own and drop it afterwards. They check `aion db migrate`, `aion db check`
and a server whose database user cannot change the schema.
`make tests-scenarios-distributed` runs those under
`distributed/`, which start two servers of one agent over one database - a2a-sdk's
cluster mode - and ask whether one of them follows, continues and cancels a task
the other is running, what becomes of the tasks of a server that died, and
whether a streamed section reaches the other server whole once it ends
(`distributed/test_stream_sections.py`, with `stream-slow`). Both
use `POSTGRES_TEST_URL` when the environment names one and start a disposable
PostgreSQL otherwise; without a database both skip themselves. The rest of the
scenarios need no database and do not wait for one.

A server that shuts down in an orderly way settles the tasks it was running
itself, so that scenario reads `server_shutdown` the moment the next process is
up. A server that is killed outright settles nothing: its tasks keep their
state until someone cancels them, which any server can, or until they have
gone without a write for longer than `AION_STALE_TASK_TIMEOUT` - an hour by
default, seconds in `distributed/test_abandoned_tasks.py` - when any other
server settles them as `task_abandoned`. These two groups start several servers per scenario, which is the
reason they are not part of `make tests-scenarios`.

It is also why both groups need a database. In-memory task storage is
a2a-sdk's single-process mode: it is limited to the life of one process and
shares nothing with another, so there is no second server to follow a task
from and nothing survives a restart. That is a property of the deployment
rather than a gap in the tests - `tests/unit/server/tasks/test_store_manager.py`
asserts it from the other side - and nothing here pretends otherwise.

Every scenario target spreads its scenarios over `SCENARIO_WORKERS`
pytest-xdist workers (default 4). Each worker starts the servers its scenarios
need, so a deployment variant may run once per worker; `SCENARIO_WORKERS=0`
runs everything in one process with one server per variant. The persistence
and distributed groups share one database across their workers: a scenario
reads and writes only its own tasks and conversations, and servers starting
together on one database is a cluster-mode deployment they have to survive
anyway. CI runs those two groups with `SCENARIO_WORKERS=0`.

`KEEP_SERVE=1` leaves the servers running after the session and prints the
port, the rendered `aion.yaml` and the log of each — the fastest way to poke at
a deployment a scenario just failed against. It runs the scenarios in one
process, so the report reaches the terminal. `PG_TEST_KEEP=1` does the same for
the database. A failing scenario carries the tail of the server log in its
report either way.

### Which installation is under test

`make tests-scenarios` starts the `aion` of the project environment, so what it
drives is the working tree.

`make tests-scenarios-dist` drives the wheel instead:
`scripts/packaging/scenarios.py` installs `dist/*.whl` with both framework
extras into a virtual environment that inherits nothing, and points the
harness at that environment's `aion` through `SCENARIOS_AION_BIN`. Pytest, the
A2A client and the harness still come from this project — they are tooling,
not the subject. By default this runs the ordinary scenarios; persistence and
distributed scenarios need PostgreSQL and run against the source checkout in
their own CI jobs. It needs a build to run against:

```bash
make dist-build && make tests-scenarios-dist
```

This is the last step of `make release-check`, and the last gate before the
upload in `publish-python.yml`.

`make tests-floors-scenarios` runs them in `.venv-floors`, the environment
`make tests-floors` builds at the oldest release of every declared range.
Pytest itself runs there, so every server is that environment's `aion`. A
feature a framework gained inside its range is listed in
`frameworks.NATIVE_SINCE`, and a scenario driving it skips there, naming the
release it needs:

```bash
make tests-floors && make tests-floors-scenarios
```

## The stream contract

Every scenario builds on the shape of a turn, which is what
[core/test_events.py](core/test_events.py) pins down. A plain turn looks like this:

| # | Event | Meaning |
|---|---|---|
| 1 | `Task` `SUBMITTED` | the stream opens; the task now exists |
| 2 | `TaskStatusUpdateEvent` `WORKING`, with a message | one reply; the first is the transition into a running task; repeated per reply |
| 3 | `TaskArtifactUpdateEvent` `aion:assistant-answer` | the last reply again, as the task's result, because the task produced no other |
| 4 | `Task` terminal | the stream closes on `COMPLETED`, `FAILED`, `CANCELED` or `INPUT_REQUIRED` |

A turn whose first event is not a status - an artifact, a streamed chunk -
gets a `WORKING` status without a message right before that event, so the task
is never `SUBMITTED` while output reaches the client.

The task stores everything the turn delivers, and a push subscriber receives
it too. Four artifacts are the SDK's own, under reserved ids the recorder
names (`STREAM_DELTA_ARTIFACT_ID` and the rest):

- `aion:stream-delta` is the answer the model streamed. A section arrives as
  chunks - the first with `append=False`, the rest with `append=True` - and
  ends with `lastChunk=True`: on its last chunk when the framework marks it,
  or else on an empty end mark after it. The text is never sent twice; the
  task joins it into one part when it stops. The streamed text never goes
  out again as a message, and every chunk arrives as the agent produced it;
  the task's history keeps the reply as the agent keeps it, a LangGraph
  graph in its messages and ADK in its session
  ([core/test_streaming.py](core/test_streaming.py)).
- `aion:thinking-delta` holds the agent's thoughts, from `Thread.thinking()`:
  one update and one text part per thought, the task's first with
  `append=False` and every later one with `append=True`
  ([core/test_thoughts.py](core/test_thoughts.py)).
- `aion:reaction` is the agent's reaction to the message a message event
  named ([core/test_reactions.py](core/test_reactions.py)).
- `aion:assistant-answer` comes right before `COMPLETED` when the task
  produced no result - no artifact of its own and no streamed answer; the
  thoughts and a reaction do not count. It carries the content of the last
  message of the completing turn and names that message in
  `aion:sourceMessageId`. A failed or cancelled task gets none
  ([core/test_assistant_answer.py](core/test_assistant_answer.py)).

`section_texts`, `thought_texts` and `reply_texts` in the recorder read what a
turn said through each of these; `section_end`, `thought` and `answer` match
the updates in a shape.

## Writing a scenario

```python
@pytest.mark.command("echo")
async def test_echo_answers_with_the_argument(client: ScenarioClient) -> None:
    events = await client.send("echo hello")

    assert_shape(events, [
        task("SUBMITTED"),
        status("WORKING", text="hello"),
        task("COMPLETED"),
    ])
```

- `client` is an A2A client on the default deployment of the framework the run
  is parametrized over; `server` is the `aion serve` behind it.
- `@pytest.mark.command("<key>")` names the command being driven. It is what
  skips the scenario on a framework listed in `frameworks.UNSUPPORTED`.
- Every scenario carries at least one suite marker from `pyproject.toml` — the
  ones whose description starts with `scenario suite -`. That is what `TAGS=`
  selects on, and what the matrix groups by.
- A scenario on a deployment other than the default carries
  `@pytest.mark.variant("<template>")`, naming the template under `configs/`
  it runs against. Naming one that does not exist is an error at collection.
- The `scenario` marker is added by the root conftest, `asyncio` and
  `timeout` by this directory's; do not write them.
- Expected strings come from `commands.py`, never from a literal in the test —
  the agent builds its answers from the same functions.
- `if framework.name == ...` in a test is not allowed. A difference is either
  an entry in a table in `frameworks.py`, with the reason — `UNSUPPORTED` for
  a command the framework cannot do, `NO_EVENT_ROUTER` for the one authoring
  surface only one adapter has — or a defect to fix. A scenario asks the
  table; it never asks which framework it is.

## Where the line with the unit tests is

A converter rule belongs in `tests/unit/langgraph`, `tests/unit/adk` or
`tests/unit/server`,
where it can be checked by calling the converter. A scenario pins one
observable consequence of that rule on the wire, once, through a real server.

If a check can be written by calling SDK code directly, it is not a scenario:
it is a unit test, and it costs a millisecond instead of a process. What the
scenarios are for is everything in between the pieces — the order events reach
a client in, what a deployment variant changes, what survives being written
down and read back.

## Adding a command

1. Add a `Command` to `COMMANDS` in `commands.py`, with the tags its scenarios
   will carry, and the helper that builds its expected answer.
2. Implement it in every agent under `agents/`, in the behaviour module named
   after its tag.
3. Write the scenarios under `core/`.
4. `make scenarios-matrix`, and commit `SCENARIOS.md` with the change.

Until an agent implements it, that agent answers `not implemented: <key>`, so
the gap shows up as a failure rather than as a wrong menu — and as
`not implemented` in the command table of the matrix.

## Adding a framework

1. Add an agent package under `agents/` that answers the whole
   contract. Its routing table lives in `behaviors.BEHAVIORS`, keyed by
   command; that is where the matrix reads what the agent implements.
2. Add a `Framework` entry to `FRAMEWORKS` in `frameworks.py`, naming the SDK
   extras its server side needs.
3. Add an `UNSUPPORTED` line for anything the framework genuinely cannot do,
   with the reason.
4. Add a native agent for it under `agents/` - the framework's own way of
   building a tool-calling agent around `native_script` - and its entry in
   `NATIVE_AGENTS`, with a `NATIVE_UNSUPPORTED` line for each capability it
   lacks.
5. `make tests-scenarios` must be green for it, with every skip coming from a
   table in `frameworks.py`.
6. `make scenarios-matrix`, and commit the matrix with the new column.

## Defects a scenario finds

Fix them. The SDK is in this repository, and a scenario that finds a defect is
a scenario, a converter fix and a unit test for the rule that was broken — in
one change. A test is never adjusted to match a broken SDK.

A defect that is knowingly deferred gets
`@pytest.mark.xfail(strict=True, reason="<issue URL>")` and an issue that says
how to reproduce it. Strict, so that the day it is fixed the xfail fails and
the marker goes away; and with the issue in the reason, because the matrix
prints that reason as the scenario's status on every framework.
