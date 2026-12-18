# Aion Python SDK

This repository builds one Python distribution, `aionto-sdk`, from `src/aion/`.
Every `aion.*` subpackage ships in the wheel and sdist. Extras install optional
third-party dependencies; they do not select Aion source packages. The
standalone npm package `libs/aion-chat-ui` has its own tooling and local
`AGENTS.md`, and is released with the SDK under its version (`RELEASE.md`).

Use this file for decisions that apply across the repository. Read the
relevant package README or maintainer guide when a task needs implementation
details. `pyproject.toml`, `Makefile`, and the tests define the current executable
contracts; reconcile this file with them when behavior changes.

## Working rules

- Keep Python docstrings, code comments, and maintainer documentation in
  English. Describe the current code and why it works as it does, without
  historical comparisons or obsolete behavior.
- Use idiomatic Python and `snake_case` for modules, variables, attributes,
  dataclass fields, parameters, and keyword arguments. Use camelCase only
  where an external wire format requires it.
- Document public APIs with Google-style docstrings. Explain non-obvious
  internal behavior where that helps maintainers; avoid boilerplate docstrings
  that merely repeat a name or signature. In sections that define injected or
  projected fields, align names and descriptions in a hanging-indent
  definition list separated by an em dash.
- A feature or behavior change is finished only when its documentation
  describes it. In the same piece of work, update the docstrings and comments
  of the code you touched; the subpackage README or `docs/development/` guide
  that owns the behavior; the descriptions in `settings.py`; `CHANGELOG.md`
  under `## Unreleased` for anything a client or an agent author can see; and
  the user-facing pages on <https://docs.aion.to> that describe it. Find what
  to update by searching the code and the docs for every name you changed:
  settings, classes, methods, wire fields, log lines users read.
- Add or update tests for changed behavior at the appropriate boundary. Do not
  add tests that only restate the implementation or add a test requirement to
  a documentation-only change.
- Every SDK-owned exception derives from
  `aion.core.exceptions.AionError`. Put public exceptions in that module and
  local internal exceptions beside the code that raises them. Preserve
  `ImportError` or `RuntimeError` compatibility through multiple inheritance
  when applicable; `A2AError` subclasses remain in the a2a-sdk hierarchy.
- No general formatter or type checker is configured for this Python project.
  Follow surrounding style and do not introduce unrelated tooling changes.
- `CHANGELOG.md` follows the a2a-python changelog
  (<https://github.com/a2aproject/a2a-python/blob/main/CHANGELOG.md>). Record
  every change a client of an agent's server or a project installing the SDK
  can notice under `## Unreleased`, in sections in this order:
  `### ⚠ BREAKING CHANGES`, `### Features`, `### Bug Fixes`,
  `### Documentation`, `### Code Refactoring`, `### Miscellaneous Chores`.
  One change is one line: `* **scope:** description ([#PR](pr link))
  ([sha](commit link))`, the description short, in the imperative and
  starting lower-case - "keep a reply's value when it carries files" - with
  `, closes [#N](issue link)` when it resolves an issue. The detail of a change
  belongs in its PR and in the documentation, not in the changelog. A change
  nobody outside the repository notices has no line, in this changelog or the
  CLI's: CI and the test suites, the release scripts and the way maintainers
  cut a release, a refactoring without an observable effect, and the pages of
  docs.aion.to, which go through their own repository. Documentation that
  ships with a package - the README PyPI and npm show, docstrings - has a
  line only when it corrects something a reader relied on. For a final
  release, `make release-prepare` renames the section to
  `## [X.Y.Z](https://github.com/Terminal-Research/aion-python-sdk/compare/vA.B.C...vX.Y.Z) (YYYY-MM-DD)`;
  a pre-release leaves it under `## Unreleased`. The sections of 0.1.0 and
  0.2.0 predate this format and stay as they were. See `RELEASE.md`.
- Commit messages and PR titles are Conventional Commits, as in a2a-python:
  `type(scope): description`, with the type `feat`, `fix`, `docs`,
  `refactor`, `test` or `chore`, the scope one of the changelog's - `core`,
  `server`, `a2a`, `files`, `langgraph`, `adk`, `authoring`, `cli` - and the
  description as in the changelog line. A breaking change is `type(scope)!:`
  with a `BREAKING CHANGE:` footer saying what a client or an agent author has
  to change. A bug is fixed by one commit `fix(scope): ...` with a test that
  fails without the fix, and one `### Bug Fixes` line; a fix of a reported
  issue says `closes #N` in the commit and in the line.
- Running a task across several instances is a2a-sdk's cluster mode, not an
  Aion mechanism: with PostgreSQL the handler gets a `VersionedTaskStore`
  (`PostgresVersionedTaskStore`) and a2a-sdk's `DatabaseTaskEventStream`,
  subclassed as `PostgresTaskEventStream` to wait on PostgreSQL's
  notifications instead of a sleep.
  Stay close to upstream; adapt only what the Aion schema or contract
  requires. `docs/development/a2a-sdk-mapping.md` is the map of every a2a-sdk
  server entry point to what Aion does with it. `a2a-sdk` is pinned to one
  release in `pyproject.toml` (and in the checking tools of
  `.github/workflows/publish-python.yml`): the overrides copy bodies of its
  methods, which change even in a patch release. Each SDK release moves the
  pin to the newest `a2a-sdk` release once `make tests-full` passes on it,
  with `FLOORS_EXCLUDE_NEWER` in the `Makefile` moved past that release's
  upload date. On every `a2a-sdk` bump:
  - diff its `DefaultRequestHandlerV2`, `ActiveTaskRegistry`, `ActiveTask`,
    `TaskManager`, `JSONRPC03Adapter` and `a2a.server.cluster` against the
    Aion overrides, and update the mapping table in the same change;
  - when `COPIED_BODIES` in `tests/unit/server/test_sdk_override_parity.py`
    fails, a body an override copies has changed: compare it with the
    override, carry the change over, and add the new hash under the release;
  - when `tests/unit/server/core/test_a2a_surface.py` fails, a method or a
    route was added or dropped: decide what the server answers, then update
    the test and the mapping table;
  - check whether upstream now offers what cluster mode lacks here - a wait
    hook in `DatabaseTaskEventStream` (Aion copies its `subscribe` to wait on
    `NOTIFY`, `aion.server.tasks.event_stream`), remote cancellation that runs
    `AgentExecutor.cancel` (Aion follows the task's journal while a turn
    runs, `aion.server.tasks.outcomes`), detection of a dead instance (Aion settles a
    running task idle past `AION_STALE_TASK_TIMEOUT`,
    `aion.server.tasks.abandoned`), journal cleanup - and adopt it rather
    than writing an Aion version;
  - when `tests/unit/db/test_a2a_migration_registry.py` fails, a2a-sdk has a
    new revision of its own migrations: write the SDK revision that makes the
    same change, or mark it `not applied` with the reason, and add its rows
    to "Database migrations" in `docs/development/a2a-sdk-mapping.md`.
- Database migrations only add. Every table in the `aion` schema, those on
  a2a-sdk's models included, comes from `aion.db.postgres.migrations`, and
  `aion.server.database` runs it with the installed frameworks' migrations.
  The `aion` schema holds the SDK's own tables only, whatever framework an
  agent runs: a framework is a plugin installed with its extra, so its
  tables - the framework's own and the ones the SDK adds for it - lie in its
  schema (`aion_langgraph`, `aion_adk`) and come from its plugin's
  `migrate_database`. The SDK's tables for ADK come from
  `aion.adk.server.tables`, whose migrations only add as well.
- `POSTGRES_SCHEMA_PREFIX` renames all three schemas of a deployment, so
  code takes a schema's name from `aion.db.schema_names` (`sdk_schema()`,
  `langgraph_schema()`, `adk_schema()`) at the moment it uses it, never from
  a literal `aion` or a module-level constant, and writes it into SQL only
  quoted (`quote_identifier`, `qualified`, `search_path_option`): the name
  keeps its case. A migration that names another schema's table builds the
  name the same way; a lock over a schema's tables is that schema's
  (`aion.db.postgres.schemas`). The `aion.db` README describes both.
  The previous release must keep working on the new schema: servers roll out
  one at a time, and a release can be rolled back onto a migrated database.
  Removing a table or column takes two releases - one where the code stops
  using it, then a later revision that drops it, listed in
  `TWO_RELEASE_REMOVALS` of `tests/unit/db/test_migrations_only_add.py`,
  which fails on any other revision that drops, renames, retypes or tightens
  a table or column. The models in `aion.db.postgres.models` describe the
  columns the migrations build; `tests/integration/db/test_models_match_migrations.py`
  compares the two.
- Leave a `TODO` in Python code only as a one-line `TODO(<slug>)`. Its
  context goes into a `## <slug>` section of `docs/development/open-items.md`:
  status, the code it concerns, what works meanwhile. The repository is
  public, so the section describes the gap, not whom or what it waits on.
  Remove the comment and the section together when the item is done;
  `tests/unit/test_open_items.py` checks that they match.
- Keep unrelated user changes intact. Commit messages, in the Conventional
  Commits form above, must read like ordinary developer messages, without AI
  attribution, `Co-Authored-By`, or generated-by markers. If a commit is
  blocked, preserve the staged state and give the exact manual commands.

## Architecture boundaries

The layer order is enforced by `[tool.importlinter]` in `pyproject.toml`.
A layer may import only layers below it. Names joined by `|` share a rank and
may not import one another.

```text
aion.cli
  └── aion.langgraph.server | aion.adk.server
        └── aion.proxy
              └── aion.server
                    └── aion.db
                          └── aion.langgraph.authoring | aion.adk.authoring
                                └── aion.mcp
                                      └── aion.api
                                            └── aion.core
```

- Keep authoring subpackages free of server, proxy, database, and CLI
  machinery. They provide framework-facing tools; the server subpackages
  implement `AgentPluginProtocol` and own framework adaptation.
- Keep model helpers in the framework's authoring subpackage. Aion model
  service calls use request-scoped principal and usage attribution rather
  than a separate direct model client in a toolkit.
- Keep `aion.mcp` importable in a base install. Keep the `aion.cli` module
  importable without the server extra; do not import `aion.server` at module
  load time.
- Treat the production proxy HTTP surface and A2A streaming behavior as
  public contracts. Preserve streaming responses and valid transfer framing;
  verify compatibility with scenario tests when changing them.
- Keep extension identity, activation, availability, advertisement, transport
  bindings, and task ownership distinct. A method extension is not merely a
  message extension; a registered method is not automatically advertised.
  Generated Agent Cards use `get_advertised()`. An extension owns a task's
  execution only when the server's executor pool holds an executor for its
  URI. Read `docs/development/extension-exposure.md` before changing
  extension exposure or routing.
- Every task runs on an executor from one pool (`TaskExecutorPool`) through one
  API, `TaskExecutor` (`stream`, `resume`, `cancel`, and `aclose` at the end
  of a shutdown): the agent's framework
  executor (`AgentFrameworkExecutor`, created by the LangGraph or ADK
  plugin) or the `ExtensionExecutor` of an executable extension the agent
  enables. The request executor drives every turn the same way - a raised
  error fails the task, an `ExtensionRejection` rejects it, the final status
  of a cancel or a shutdown is the server's - and the pool only looks the
  executors up and closes them at the end of a shutdown.
  Executable extensions are registered from the list `aion.server` ships
  (`EXECUTABLE_EXTENSIONS`) in one step of `AppFactory._initialize`, and
  their executors are created with their `aion.yaml` options; an executor
  that cannot be created stops the server. Everything particular to an
  extension - its payload, its callers, one task per context, artifact
  versions - is inside its executor. Every turn, of any executor, reads its
  conversation (tasks, generation, artifact versions) with
  `aion.core.agent.conversation`, which the server installs on the turn's
  runtime context. Behavior evolution is a thin wrapper that imports its toolkit
  lazily. Read `docs/development/executable-extensions.md` before changing
  them. The SDK's tests use `tests/support/executors.py`, the scripted
  executor and a stand-in evolution toolkit in
  `tests/support/scripted_executor`; the SDK's CI installs no real toolkit,
  and a toolkit is tested in its own repository.
- Preserve the external streaming contract: close every outbound stream with
  a full `Task`, including completed and failed executions and the
  initial-task resume path. Cancellation is a `Message`. Keep the shared
  `aion.server.a2a.outbox` behavior consistent across framework adapters.
  Use relevant unit and scenario tests when changing these paths.

## Dependencies and generated files

- `aionto-sdk` is a public library installed into existing projects, and
  every bound it declares becomes a bound on those projects. Prefer ranges as
  wide as the code can reasonably support. The points below are defaults to
  follow where they make sense, not absolute rules; when the cost of
  following one outweighs what it gives, depart from it and say why in the
  bound's comment:
  - Prefer not to raise a floor to use a newer feature or to simplify code.
    Use the feature when the installed release has it, keep the older path,
    and document the release the feature needs (scenarios gate such cases
    with `frameworks.NATIVE_SINCE`).
  - Prefer not to add a ceiling that rules out one broken combination when
    it also rules out releases a project may need. When a dependency moves to
    an incompatible generation (a new major version, or an API that replaces
    a package), consider supporting both generations, chosen by what is
    installed. When no fix is possible on our side, make the error name the
    real cause and the fix.
  - Pin exactly only what the code cannot follow across releases, such as
    the a2a-sdk internals the server copies.
  - Every bound narrower than the dependency's own range carries a comment in
    `pyproject.toml` that says why and when it can go.
- Put dependencies required by the base install in
  `[project].dependencies`. Put optional dependencies in the owning extra;
  mirror them in the explicitly listed `langgraph-server` and `adk-server`
  composite extras where applicable. Shared dependencies belong to their
  owning package, not duplicate consumer declarations.
- Keep code compatible with Python 3.12 and the declared minimum dependency
  versions. `make tests-floors` checks those floors in an environment of its
  own, `.venv-floors` (with `uv` from the dev group; it fetches Python 3.12
  if it has to), and leaves the development environment alone. It resolves
  only releases up to `FLOORS_EXCLUDE_NEWER` in the `Makefile`, and fails on
  a floor that is neither installed nor recorded in `RAISED_BY_SIBLING` in
  `scripts/packaging/floors.py`; a floor raised on purpose goes there with
  the sibling that raises it. Move the cutoff date and `RAISED_BY_SIBLING`
  together, in one commit.
- Do not commit `poetry.lock`. For the project environment, install with
  `poetry install -E langgraph-server -E adk-server --with dev`. The
  `installer.re-resolve = true` setting in `poetry.toml` is required; use
  `make check-env` after installation or dependency changes.
- Treat `src/aion/api/gql/generated/` as generated from
  `graphql/schema.graphql` and `graphql/queries.graphql`. Change the source
  operations or schema and regenerate with `poetry run ariadne-codegen client`
  instead of hand-editing generated client code.
- Treat `src/aion/cli/bin/cli.mjs` as a bundled output of
  `libs/aion-chat-ui`. Edit its TypeScript source and rebuild the bundle.
  Verify the staging destination when refreshing the Python bundle.
  `make chat-bundle-check` confirms the committed bundle is what the sources
  build.

## Tests and validation

Run tests through the repository's Make targets so each suite gets its own
setup and teardown. `make help` lists targets; `tests/README.md` explains
selection. The suite directory determines its pytest marker, so do not add
`unit`, `integration`, or `scenario` markers by hand. Every test runs on the
SDK's defaults, never on the machine's configuration: `tests/conftest.py`
removes the variables the SDK reads and switches `.env` loading off before
collection, and a unit test may connect to localhost only. A test that needs a
setting sets it with `monkeypatch`; see "The environment a test runs in" in
`tests/README.md`. Python test-package directories need an `__init__.py` to
avoid module-name collisions; data-only fixture and configuration directories
do not.

- Unit behavior: while developing, run the tests of the affected module, for
  example `make tests-unit TEST_PATHS="tests/unit/server" ARGS="-k websocket -x"`.
  Before finishing a task, run the whole unit suite with `make tests-unit`.
  It runs on four pytest-xdist workers; `UNIT_WORKERS=0` runs it in one
  process for `--pdb` or `-s`. `tests/unit` mirrors `src/aion`; shared unit
  builders live in `tests/unit/support`. `make tests-unit-python PY=3.12`
  runs it on another Python in `.venv-py3.12`, built by uv, and
  `make tests-unit-versions` on every other version of the CI matrix.
- Real PostgreSQL, real process trees, or elapsed timeout behavior:
  `make tests-integration`, optionally with `TEST_PATHS=` and `ARGS=`.
  Run the relevant integration suite before committing changes to these
  boundaries. The target starts and removes a disposable PostgreSQL
  container unless `POSTGRES_TEST_URL` is supplied.
- Public A2A, proxy, agent-framework, or wire behavior: run the relevant
  `make tests-scenarios` selection. It starts real `aion serve` processes on
  four pytest-xdist workers, as the database-backed targets do; `SCENARIO_WORKERS=0`
  runs a target in one process for `--pdb` or `-s`. `TAGS=` and `FRAMEWORK=`
  narrow it. Run database-backed groups with
  `make tests-scenarios-persistence` or `make tests-scenarios-distributed`.
  Read `tests/scenarios/README.md` for selection and scope.
- New or changed cross-package imports: `make lint-imports`.
- Extras, packaging, or installation behavior: `make dist-build` followed by
  `make dist-check`; use `make dist-smoke` when the clean-install contract
  changes. `make tests-scenarios-dist` runs selected scenarios against the
  built wheel. Check its marker selection when adding scenario groups.
- Changes to scenario inventory: `make scenarios-matrix` regenerates
  `tests/scenarios/SCENARIOS.md`; commit the generated matrix with the tests.
- Complete validation: `make tests-full` runs everything CI checks on a pull
  request - unit on every Python of the CI matrix and at the oldest allowed
  dependencies, the LangGraph MCP helpers on mcp 2, the layer contract, the scenario matrix, integration, every
  scenario group, the build and the packaging contract - and then the
  release workflow's checks of the built files: clean-install smoke and the
  scenarios against the wheel. It clears narrowing selectors. Run it
  deliberately, not as a routine end-of-task check: the full source-checkout
  gate runs on every pull request in CI. Require its `CI result` check in the
  `main` ruleset to block a failing merge; see `docs/development/ci.md`.
- Release preparation: `make release-check` runs the full non-publishing
  gate. `make release` publishes; follow `RELEASE.md` for that workflow.

`POSTGRES_TEST_URL` gives the test targets ownership of the specified
database: integration tests migrate and truncate it, and the database-backed
scenarios migrate it and write their own tasks to it. Point it only at a
disposable test database. Without it, `tests-integration`,
`tests-scenarios-persistence` and `tests-scenarios-distributed` share one
local container and port, and each stops it when it finishes: run them one
after another, never side by side from separate shells or background jobs.
`PG_TEST_KEEP=1` retains the local test container while debugging.

Run checks relevant to the change, fix failures caused by it, and report what
was run. There is no need to run every suite for a documentation-only edit.

## Repository map

- `aion.core`: protocol models, extension registry, configuration and runtime
  abstractions, settings, logging types, the public exception hierarchy, and
  the codes and error shape executable extensions share (`aion.core.a2a`).
- `aion.api`: GraphQL and HTTP control-plane clients, token management,
  capability addressing, Files and model-service clients.
- `aion.mcp`: base-install MCP endpoint builders and a lazily loaded ASGI
  proxy.
- `aion.langgraph.authoring` and `aion.adk.authoring`: framework-facing
  authoring helpers, model routing, tools, and invocation support.
- `aion.db`: PostgreSQL manager, repositories and migrations, including
  a2a-sdk's `task_versions` and `task_events` tables.
- `aion.server`: generic A2A app, plugin discovery, the executor pool, task
  and file lifecycle, platform link, extensions and their executors, push
  notifications, and observability. The streamed answer and the agent's thoughts are
  artifacts the task stores like any other.
- `aion.proxy`: public multi-agent proxy and streaming response handling.
- `aion.langgraph.server` and `aion.adk.server`: framework plugins and
  adapters for execution, state, streams, and A2A conversion.
- `aion.cli`: the `aion` command, including `serve`, `chat`, and `logs`.
  Its bundled chat client sends welcomes for newly allocated contexts on
  connection or `/clear`, and reuses restored contexts without another welcome.
- `libs/aion-chat-ui`: standalone React/Ink npm CLI; follow its local
  `AGENTS.md` for package-specific work.

Update this map only when a subpackage is added, removed, changes
responsibility, or moves in the layer order. Put implementation details in the
relevant package README or maintainer guide.

## Documentation ownership

User-facing docs are published at <https://docs.aion.to>; update the pages
there that describe behavior you change. Link to the page that owns a topic
rather than duplicating it here; do not create Markdown files that only
forward to a URL.
`docs/development/` holds repository-specific maintainer guides, and
`RELEASE.md` holds the release procedure and `CHANGELOG.md` the
client-visible changes per release. The root `README.md` is the PyPI
page and `libs/aion-chat-ui/README.md` the npm page: keep them short and
use absolute links. Claude Code edits these two through the `public-readme`
skill in `.claude/skills`: a `PreToolUse` hook in `.claude/settings.json`
denies an edit of either file until the skill has been invoked in the
session. Codex, and edits made through the shell (`sed`, `cat >`), are not
checked. Existing subpackage READMEs
describe their local code; update the document that owns behavior you change.
Test-suite guidance lives beside the suite, with the generated scenario matrix
maintained through `make scenarios-matrix`.
