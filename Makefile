.DEFAULT_GOAL := help

# The disposable database the integration tests migrate and truncate. It is
# deliberately not port 5432: those tables are dropped and refilled, and a
# local development database must never be the one that happens to answer.
PG_TEST_CONTAINER := aion-db-test
PG_TEST_PORT := 54329
PG_TEST_URL := postgresql://postgres:postgres@localhost:$(PG_TEST_PORT)/postgres

# A named variable rather than the ordinary connection setting, because these
# tests destroy what they find. An address must be given the meaning "this
# database may be wiped" before anything wipes it.
#
# Defaulted, not required: the container above is what it names, and
# `pg-test-ready` starts it. Set it in the environment - in CI, or for a
# PostgreSQL of your own - and nothing here touches Docker at all.
POSTGRES_TEST_URL ?= $(PG_TEST_URL)

# Read once, here, before anything below gets a chance to rebind the variable
# for one target's recipe. A target-specific `export ... :=` (used below to
# keep the variable out of plain `make tests-unit`) creates its own binding with
# origin "file" inside that recipe, so asking $(origin POSTGRES_TEST_URL)
# inside with_pg_test itself would always answer "file" - this is computed
# where the only binding in scope is still the real one.
POSTGRES_TEST_URL_IS_EXTERNAL := $(filter environment command line,$(origin POSTGRES_TEST_URL))

.PHONY: help tests tests-unit tests-integration tests-full tests-scenarios tests-scenarios-persistence \
	tests-scenarios-pg tests-scenarios-distributed \
	tests-scenarios-dist tests-floors tests-floors-scenarios tests-mcp2 tests-unit-python tests-unit-versions scenarios-matrix lint-imports release-prepare release-check release check-env chat-bundle-check tests-chat chat-pack-check \
	dist-build dist-check dist-smoke pg-test-up pg-test-down

# `make help` lists targets in file order, under the `##@` heading above them.
# A new target goes under the heading it belongs to.
help: ## Show available commands
	@awk 'BEGIN {FS = ":.*## "} \
		/^##@ / {printf "\n\033[1m%s\033[0m\n", substr($$0, 5); next} \
		/^[a-zA-Z_-]+:.*## / {printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

##@ Tests

# The three suites are three directories - tests/unit, tests/integration and
# tests/scenarios - and the directory is what a target runs. tests/conftest.py
# puts the matching marker on every item, so `-m` combines suites in ARGS,
# but nothing here selects by marker. TEST_PATHS= narrows a run to part of a
# suite; ARGS= is pytest options and goes through untouched. They are two
# variables because a path in ARGS would land next to the suite's own
# directory, and the tests under it would be collected twice.
TEST_PATHS ?=

# A target takes TEST_PATHS under its own suite's directories only, checked
# here before pytest starts and before any container does: `make tests-unit
# TEST_PATHS=tests/integration` must not run integration tests with no
# database under them, and no `-m` on the command line could hold that,
# because the last `-m` given wins and ARGS comes last. $(1) is the
# directories allowed; a path is one of them, or anything under one, node
# ids included. Both sides go through abspath first, so that `..` and `.`
# are resolved before the comparison rather than matched as path components:
# tests/unit/../integration is tests/integration, and ./tests/unit is
# tests/unit.
empty :=
space := $(empty) $(empty)
under = $(subst $(space),|,$(foreach dir,$(abspath $(1)),$(dir)|$(dir)/*))
define require_under
	for path in $(abspath $(TEST_PATHS)); do \
		case "$$path" in \
			$(call under,$(1)) ) ;; \
			*) echo "TEST_PATHS: $$path is not under $(1) - not this target's suite" >&2; exit 2 ;; \
		esac; \
	done
endef

# The unit suite runs on pytest-xdist workers. UNIT_WORKERS takes whatever
# `pytest -n` takes: a number, `auto` or `logical`; 0 runs every test in the
# pytest process itself, which is what `--pdb` and `-s` debugging need. CI
# sets its own count for the runner's cores.
UNIT_WORKERS ?= 4

tests-unit: ## Run the unit suite (make tests-unit ARGS="-k platform_link" TEST_PATHS="tests/unit/core" UNIT_WORKERS=0)
	@$(call require_under,tests/unit)
	poetry run pytest -n $(UNIT_WORKERS) $(if $(TEST_PATHS),$(TEST_PATHS),tests/unit) $(ARGS)

# uv comes from the dev group, so a `poetry install` is enough for the targets
# that use it; one on PATH is used first, which is how CI provides it without
# Poetry.
DEV_UV = $(or $(shell command -v uv 2>/dev/null),$(shell poetry run sh -c 'command -v uv' 2>/dev/null))

# The unit suite on another Python than the project environment's. Each
# version gets an environment of its own, `.venv-py<version>`, built afresh by
# uv from the newest releases the declared ranges allow - what the CI unit job
# installs on that version - and the project environment is left alone. uv
# downloads the interpreter when none is installed.
#
# TEST_PYTHONS is the unit job's matrix in .github/workflows/python-ci.yml;
# keep the two in step. `tests-unit-versions` runs every version in it but the
# project environment's own, which `tests-unit` already covers.
TEST_PYTHONS ?= 3.12 3.13 3.14
PY ?= 3.12
PY_VENV = .venv-py$(PY)
PY_BIN = $(PY_VENV)/bin/python

tests-unit-python: UV := $(DEV_UV)
tests-unit-python: ## Run the unit suite on Python PY in .venv-py<PY> (make tests-unit-python PY=3.13)
	@$(call require_under,tests/unit)
	@test -n "$(UV)" || { \
		echo "tests-unit-python needs uv: run 'poetry install --with dev', or see https://docs.astral.sh/uv/getting-started/installation/" >&2; \
		exit 2; \
	}
	$(UV) venv --clear --seed --python $(PY) $(PY_VENV)
	$(UV) pip install --python $(PY_BIN) packaging
	$(PY_BIN) ./scripts/packaging/floors.py --test-requirements > $(PY_VENV)/test-requirements.txt
	$(UV) pip install --python $(PY_BIN) -r $(PY_VENV)/test-requirements.txt -e ".[langgraph-server,adk-server]"
	$(PY_BIN) ./scripts/packaging/envcheck.py
	$(PY_BIN) -m pytest -n $(UNIT_WORKERS) $(if $(TEST_PATHS),$(TEST_PATHS),tests/unit) $(ARGS)

tests-unit-versions: ## Run the unit suite on every TEST_PYTHONS version but the project environment's
	@current=$$(poetry run python -c 'import sys; print("%d.%d" % sys.version_info[:2])') || exit 2; \
	failed=; \
	for version in $(TEST_PYTHONS); do \
		if [ "$$version" = "$$current" ]; then \
			echo "Python $$version is the project environment's: make tests-unit covers it"; \
			continue; \
		fi; \
		$(MAKE) tests-unit-python PY=$$version || failed="$$failed $$version"; \
	done; \
	if [ -n "$$failed" ]; then echo "unit suite failed on Python$$failed" >&2; exit 1; fi

# tests/ is a directory, so without this rule "make tests" would succeed
# without running any tests. Fail explicitly rather than silently passing.
tests:
	@echo "Use make tests-unit or make tests-full" >&2; exit 2

# Run a command with a database under it, and take the database away again.
#
# The container is started before the command and stopped after it, whatever
# the command's outcome - the exit status is carried across the teardown, so a
# failing suite still fails the target. Set PG_TEST_KEEP=1 to leave the
# container up between runs while debugging one.
#
# An externally supplied POSTGRES_TEST_URL means someone else owns the
# database - CI, or a PostgreSQL of your own - and then nothing here touches
# Docker at all. Checked by origin, not by value: a value that happens to
# match the default is still someone else's database if it came from the
# environment, and string equality cannot tell the two apart.
define with_pg_test
	if [ -n "$(POSTGRES_TEST_URL_IS_EXTERNAL)" ]; then \
		echo "[pg] using POSTGRES_TEST_URL from the environment"; \
		$(1); \
	else \
		$(MAKE) --no-print-directory pg-test-up || exit 1; \
		$(1); status=$$?; \
		if [ -n "$(PG_TEST_KEEP)" ]; then \
			echo "[pg] $(PG_TEST_CONTAINER) left running (PG_TEST_KEEP)"; \
		else \
			$(MAKE) --no-print-directory pg-test-down; \
		fi; \
		exit $$status; \
	fi
endef

# Export the database URL only for targets that use it. A global export
# would hand the default container's address to `make tests-unit` without
# starting that container.
tests-integration: export POSTGRES_TEST_URL := $(POSTGRES_TEST_URL)
tests-integration: ## Run integration tests; run before you commit
	@$(call require_under,tests/integration)
	@$(call with_pg_test,poetry run pytest $(if $(TEST_PATHS),$(TEST_PATHS),tests/integration) $(ARGS))

# The scenario suite, tests/scenarios: a real `aion serve` per framework and
# deployment variant, driven over A2A. None of the targets above runs it - it
# starts processes and takes a minute. The targets below separate the
# in-memory, persistence, and distributed variants; the built wheel has a
# separate release check. `tests/scenarios/README.md` explains the suite.
#
#   TAGS="smoke events"   only those suites (any of them)
#   FRAMEWORK=adk         one framework instead of all of them
#   ARGS="-x -vv"         straight through to pytest
#   KEEP_SERVE=1          leave the servers up afterwards and say where
TAGS ?=
FRAMEWORK ?=

# Without TAGS, everything except the two groups that need a database and
# have targets of their own: persistence restarts servers over one database,
# distributed runs two servers over one database.
SCENARIO_TAGS := $(if $(TAGS),$(shell echo "$(TAGS)" | sed 's/  */ or /g'),not persistence and not distributed)
SCENARIO_EXPR := scenario and ($(SCENARIO_TAGS))
FRAMEWORK_FILTER := $(if $(FRAMEWORK),-k "[$(FRAMEWORK)]",)

# Every scenario target runs on pytest-xdist workers. Each worker starts the
# servers its scenarios need. SCENARIO_WORKERS takes what `pytest -n` takes;
# 0 runs every scenario in the pytest process itself, which `-s` and `--pdb`
# need. KEEP_SERVE forces 0: a worker's report of the servers it left running
# would not reach this terminal. The database-backed groups share one
# database across workers: each scenario reads and writes only its own tasks
# and conversations, and servers starting together on it is a cluster-mode
# deployment they have to survive anyway.
SCENARIO_WORKERS ?= 4
SCENARIO_N := -n $(if $(KEEP_SERVE),0,$(SCENARIO_WORKERS))
# `--dist loadfile` keeps a module on one worker, so a server a module shares
# between its scenarios - a deployment variant, a distributed pair - is not
# started on every worker. Persistence starts a server per scenario and
# spreads them one by one.
SCENARIO_XDIST := $(SCENARIO_N) --dist loadfile

tests-scenarios: ## Run the scenarios against this working tree (TAGS=, FRAMEWORK=, SCENARIO_WORKERS=)
	poetry run pytest tests/scenarios -m "$(SCENARIO_EXPR)" $(SCENARIO_XDIST) $(FRAMEWORK_FILTER) $(ARGS)

# The scenarios that restart a server and expect the tasks to still be there.
# The database is handled the way the integration targets handle it, and by
# the same definition: an externally supplied POSTGRES_TEST_URL is used as is,
# otherwise a disposable container is started and stopped around the run. The
# target is named for what it proves rather than for the store that backs it;
# `tests-scenarios-pg` remains as a compatibility alias for existing local workflows.
tests-scenarios-persistence: export POSTGRES_TEST_URL := $(POSTGRES_TEST_URL)
tests-scenarios-persistence: ## Run the persistence scenarios against a real database (SCENARIO_WORKERS=)
	@$(call with_pg_test,poetry run pytest tests/scenarios -m "scenario and persistence" \
		$(SCENARIO_N) --dist load $(FRAMEWORK_FILTER) $(ARGS))

tests-scenarios-pg: tests-scenarios-persistence ## Alias for tests-scenarios-persistence

# The scenarios that run two servers of one agent over one database and ask
# whether one of them follows, continues and cancels a task the other runs.
# Same database contract as the persistence target. A plain `make
# tests-scenarios` leaves them out: they need that database and start two
# servers per scenario.
tests-scenarios-distributed: export POSTGRES_TEST_URL := $(POSTGRES_TEST_URL)
tests-scenarios-distributed: ## Run the distributed scenarios against a real database (SCENARIO_WORKERS=)
	@$(call with_pg_test,poetry run pytest tests/scenarios -m "scenario and distributed" \
		$(SCENARIO_XDIST) $(FRAMEWORK_FILTER) $(ARGS))

# Everything the repository tests, in one run: what CI checks on a pull
# request - the unit suite on every TEST_PYTHONS version and at the oldest
# allowed dependencies, the LangGraph MCP helpers on mcp 2, the layer contract, the scenario matrix, integration
# and every scenario group, the build and the packaging contract - followed by
# what the release workflow adds before an upload: clean installs of the built
# files and the scenarios against the wheel. The quick groups go first, so a
# broken change stops the run early.
#
# Selectors are cleared so command-line TEST_PATHS, ARGS, TAGS, FRAMEWORK,
# SMOKE_ARGS or SCENARIOS_ARGS cannot make "full" silently partial. Each
# database-backed target manages its own disposable PostgreSQL lifecycle. The
# groups run one after another because they share that one container name and
# port; CI runs them as separate jobs, each with its own database.
tests-full: ## Run every test and check of CI and the release workflow
	$(MAKE) tests-unit TEST_PATHS= ARGS=
	$(MAKE) lint-imports
	poetry run ./scripts/scenarios_matrix.py --check
	$(MAKE) tests-unit-versions TEST_PATHS= ARGS=
	$(MAKE) tests-floors ARGS=
	$(MAKE) tests-floors-scenarios TAGS= FRAMEWORK= ARGS=
	$(MAKE) tests-mcp2 ARGS=
	$(MAKE) tests-integration TEST_PATHS= ARGS=
	$(MAKE) tests-scenarios TAGS= FRAMEWORK= ARGS=
	$(MAKE) tests-scenarios-persistence FRAMEWORK= ARGS=
	$(MAKE) tests-scenarios-distributed FRAMEWORK= ARGS=
	./scripts/release.py npm-version > /dev/null
	$(MAKE) chat-bundle-check
	$(MAKE) tests-chat
	$(MAKE) chat-pack-check
	$(MAKE) dist-build
	$(MAKE) dist-check
	$(MAKE) dist-smoke SMOKE_ARGS=
	$(MAKE) tests-scenarios-dist SCENARIOS_ARGS=

# The same scenarios, against the wheel in dist/ rather than the working tree:
# `poetry run`, because pytest and the A2A client come from this project's
# environment - the installation under test is the clean venv the script
# builds, and the agents reach it through SCENARIOS_AION_BIN.
tests-scenarios-dist: ## Run the scenarios against the built wheel in a clean venv
	poetry run ./scripts/packaging/scenarios.py $(SCENARIOS_ARGS)

##@ Checks

lint-imports: ## Check the layer contract between the aion.* subpackages
	poetry run lint-imports

# Not a test run: it collects the scenarios and reads the registries, and
# rewrites the document they describe. CI runs the same script with --check.
scenarios-matrix: ## Regenerate tests/scenarios/SCENARIOS.md from the suite
	poetry run ./scripts/scenarios_matrix.py

# `poetry run`, because the environment under inspection is the project's own -
# the script reports on whichever interpreter runs it.
check-env: ## Check the installed environment for duplicate or broken packages
	poetry run ./scripts/packaging/envcheck.py

# `aion chat` runs src/aion/cli/bin/cli.mjs, a bundle of libs/aion-chat-ui
# committed beside the Python code. The check builds the bundle again from the
# current sources into a scratch directory and compares the SHA-256 of the two.
# libs/aion-chat-ui/dist is left alone: a source checkout's `aion chat` runs
# from there. The build is reproducible - the same sources and lockfile give
# the same bytes - so a different hash means the committed bundle came from
# other sources.
#
# The dependencies are reinstalled with `npm ci` whenever package.json or
# package-lock.json is newer than the last install, so the bundle is built from
# the locked versions rather than from whatever an earlier install left.
CHAT_UI := libs/aion-chat-ui
CHAT_BUNDLE := src/aion/cli/bin/cli.mjs
SHA256 := python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())'

$(CHAT_UI)/node_modules/.package-lock.json: $(CHAT_UI)/package.json $(CHAT_UI)/package-lock.json
	cd $(CHAT_UI) && npm ci

chat-bundle-check: $(CHAT_UI)/node_modules/.package-lock.json ## Check that the bundled aion chat client is built from libs/aion-chat-ui
	@out=$$(mktemp -d) && trap 'rm -rf "$$out"' EXIT && \
	(cd $(CHAT_UI) && ./node_modules/.bin/tsup --config tsup.config.ts --out-dir "$$out" > /dev/null) && \
	built=$$($(SHA256) "$$out/cli.mjs") && bundled=$$($(SHA256) $(CHAT_BUNDLE)) && \
	if [ "$$built" = "$$bundled" ]; then \
		echo "$(CHAT_BUNDLE) is current: sha256 $$bundled"; \
	else \
		echo "$(CHAT_BUNDLE) is stale: sha256 $$bundled, $(CHAT_UI) builds $$built" >&2; \
		echo "Rebuild and stage it: cd $(CHAT_UI) && npm run prepare:python" >&2; \
		exit 1; \
	fi

tests-chat: $(CHAT_UI)/node_modules/.package-lock.json ## Run the tests of the aio CLI in libs/aion-chat-ui
	cd $(CHAT_UI) && npm test

chat-pack-check: $(CHAT_UI)/node_modules/.package-lock.json ## Pack the aio CLI as npm would publish it and check its --version
	python3 scripts/packaging/cli_pack.py

# The other direction of the compatibility question. Every other target here
# runs against the newest release in each declared range; this one installs the
# oldest, so that `langgraph>=1.0.0` and `google-adk>=1.27.1` mean what the
# manifest says rather than only having been typed there.
#
# uv rather than Poetry, for the one thing Poetry cannot do: `--resolution
# lowest-direct` takes every dependency this project declares to the oldest
# release the whole graph still allows, while letting their own dependencies
# resolve normally. Pinning each floor exactly instead would collide the extras
# against each other - google-adk 1.27.1 asks for fastapi>=0.124.1 while the
# server extra declares >=0.115.2, and both are true - and report a conflict
# nobody would ever install.
#
# It builds an environment of its own, `.venv-floors`, on Python 3.12, the
# bottom of requires-python, rather than downgrading the development one: the
# test tooling from the dev group first, then the project at its floors. An
# environment that was first installed at the newest releases and then
# lowered keeps whatever those releases pulled in and nothing needs any more,
# and `envcheck.py` rightly fails on such an orphan's unmet requirements.
#
# `--upgrade` is what makes the resolution take the floors at all: without it
# uv keeps any installed version that still satisfies a requirement. That is
# how this job once ran the unit suite against the newest releases while
# reporting every floor as "resolved to" something higher. `floors.py --check`
# now fails on a floor that is neither installed nor recorded as raised by a
# sibling, so a run that lowers nothing cannot pass again.
#
# `--exclude-newer` holds the resolution still. Only this project's own
# dependencies go to their floors; theirs resolve to the newest release that
# fits, so without a cutoff an upstream release can move a floor in or out of
# RAISED_BY_SIBLING with no commit here, and turn the job red in either
# direction. FLOORS_EXCLUDE_NEWER is moved on purpose, in the same commit as
# whatever RAISED_BY_SIBLING change the new resolution needs. The jobs that
# install the newest releases keep covering everything published since.
#
# Ask for langgraph-checkpoint directly in this test install only. The
# PostgreSQL backend allows both 2.x and 3.x. If uv picks 3.x first,
# it lifts langgraph and langgraph-prebuilt past their 1.0.0 floors.
FLOORS_PYTHON ?= 3.12
FLOORS_EXCLUDE_NEWER ?= 2026-12-09
FLOORS_VENV := .venv-floors
FLOORS_PY := $(FLOORS_VENV)/bin/python
FLOORS_UV_PIP = $(UV) pip install --python $(FLOORS_PY) --exclude-newer $(FLOORS_EXCLUDE_NEWER)

tests-floors: UV := $(DEV_UV)
tests-floors: ## Install the oldest allowed dependencies in .venv-floors and run the unit suite there
	@test -n "$(UV)" || { \
		echo "tests-floors needs uv: run 'poetry install --with dev', or see https://docs.astral.sh/uv/getting-started/installation/" >&2; \
		exit 2; \
	}
	$(UV) venv --clear --seed --python $(FLOORS_PYTHON) $(FLOORS_VENV)
	$(FLOORS_UV_PIP) packaging
	$(FLOORS_PY) ./scripts/packaging/floors.py --test-requirements > $(FLOORS_VENV)/test-requirements.txt
	$(FLOORS_UV_PIP) -r $(FLOORS_VENV)/test-requirements.txt
	$(FLOORS_UV_PIP) --resolution lowest-direct --upgrade -e ".[langgraph-server,adk-server]" langgraph-checkpoint
	$(FLOORS_PY) ./scripts/packaging/envcheck.py
	$(FLOORS_PY) ./scripts/packaging/floors.py --check
	$(FLOORS_PY) -m pytest -n $(UNIT_WORKERS) tests/unit $(ARGS)

# The scenarios, in the environment `make tests-floors` built: pytest runs
# there, so every server the harness starts is the `aion` beside that
# interpreter, at the oldest releases. A feature a framework gained inside its
# range skips there, naming the release it needs (`frameworks.NATIVE_SINCE` in
# tests/scenarios). The groups that need a database keep their own targets.
tests-floors-scenarios: ## Run the scenarios in the .venv-floors tests-floors built (TAGS=, FRAMEWORK=, SCENARIO_WORKERS=)
	@test -x $(FLOORS_PY) || { \
		echo "tests-floors-scenarios runs in $(FLOORS_VENV): run 'make tests-floors' first" >&2; \
		exit 2; \
	}
	$(FLOORS_PY) -m pytest tests/scenarios -m "$(SCENARIO_EXPR)" $(SCENARIO_XDIST) $(FRAMEWORK_FILTER) $(ARGS)

# LangGraph's Aion MCP helpers on mcp 2. LangChain reaches MCP through
# langchain-mcp-adapters, which the LangGraph extras install and which works
# with mcp below 2, or through langchain.mcp (langchain 1.4+ with its `mcp`
# extra), which is built on FastMCP and requires mcp 2. The development
# environment and every other job hold mcp 1, so this one builds
# `.venv-mcp2` with `langchain[mcp]` beside the LangGraph extra and runs the
# LangGraph authoring and MCP unit tests there, against a real FastMCP server
# on localhost. It fails before the tests when the resolution did not take
# mcp 2, so the langchain.mcp tests cannot pass by being skipped.
MCP2_PYTHON ?= 3.13
MCP2_VENV := .venv-mcp2
MCP2_PY := $(MCP2_VENV)/bin/python
MCP2_UV_PIP = $(UV) pip install --python $(MCP2_PY)

tests-mcp2: UV := $(DEV_UV)
tests-mcp2: ## Install langchain[mcp] (mcp 2) in .venv-mcp2 and run the LangGraph MCP unit tests there
	@test -n "$(UV)" || { \
		echo "tests-mcp2 needs uv: run 'poetry install --with dev', or see https://docs.astral.sh/uv/getting-started/installation/" >&2; \
		exit 2; \
	}
	$(UV) venv --clear --seed --python $(MCP2_PYTHON) $(MCP2_VENV)
	$(MCP2_UV_PIP) packaging
	$(MCP2_PY) ./scripts/packaging/floors.py --test-requirements > $(MCP2_VENV)/test-requirements.txt
	$(MCP2_UV_PIP) -r $(MCP2_VENV)/test-requirements.txt
	$(MCP2_UV_PIP) -e ".[langgraph-authoring]" "langchain[mcp]>=1.4"
	$(MCP2_PY) -c 'import importlib.metadata as m, importlib.util as u, sys; v = m.version("mcp"); sys.exit(None if v.startswith("2.") and u.find_spec("fastmcp") else f"tests-mcp2 resolved mcp {v}; it needs mcp 2 with fastmcp")'
	$(MCP2_PY) -m pytest -n $(UNIT_WORKERS) tests/unit/langgraph/authoring tests/unit/mcp $(ARGS)

##@ Distribution

# Into an emptied dist/. check.py insists on finding exactly one wheel and one
# sdist there, and a stale artifact from an earlier version - or from the
# five-package layout this repository used to build - would trip it.
dist-build: ## Empty dist/ and build the wheel and the sdist into it
	rm -rf dist
	poetry build

dist-check: ## Check the built distributions against the packaging contract
	poetry run ./scripts/packaging/check.py

# Not `poetry run`: the point is a clean environment, and the venvs the script
# builds must inherit nothing from this project's. SMOKE_ARGS is where the
# interpreter goes - `make dist-smoke SMOKE_ARGS="--python 3.12"`.
dist-smoke: ## Install the built distributions into clean venvs and use them
	./scripts/packaging/smoke.py $(SMOKE_ARGS)

##@ Release

# Three commands that all read the version from pyproject.toml and take none.
# One release publishes aionto-sdk to PyPI and @terminal-research/aion
# (libs/aion-chat-ui) to npm under that version. `release-prepare` writes it,
# as npm spells it, into the npm package, rebuilds the bundled CLI and, for a
# final release, names `## Unreleased` in both changelogs after it.
# `release-check` checks both changelogs and the npm package's version, then runs
# check-env, tests, lint-imports, chat-bundle-check, tests-chat,
# chat-pack-check, dist-build, dist-check, dist-smoke and tests-scenarios-dist
# in that order and publishes nothing. `release` runs the same gate after a
# preflight over git, GitHub, PyPI and npm, asks, and creates the v* GitHub
# Release that starts publish-python.yml - the uploads themselves happen
# there, PyPI's behind the reviewer of the `pypi` environment, then npm's.
# RELEASE_ARGS goes to the script (`--python 3.12` picks the interpreter for
# both clean-environment steps); YES=1 answers the prompt for a run without a
# terminal.
release-prepare: ## Give the npm package, the bundled CLI and the changelogs the version in pyproject.toml
	./scripts/release.py prepare

release-check: ## Run every release check without publishing anything
	./scripts/release.py check $(RELEASE_ARGS)

release: ## Check, confirm, and publish the version in pyproject.toml
	./scripts/release.py publish $(if $(YES),--yes) $(RELEASE_ARGS)

##@ PostgreSQL

pg-test-up: ## Start the disposable PostgreSQL and wait for it
	@if docker exec $(PG_TEST_CONTAINER) pg_isready -U postgres >/dev/null 2>&1; then \
		echo "[pg] $(PG_TEST_CONTAINER) is already running"; \
		exit 0; \
	fi; \
	docker rm -f $(PG_TEST_CONTAINER) >/dev/null 2>&1 || true; \
	docker run --rm --name $(PG_TEST_CONTAINER) -e POSTGRES_PASSWORD=postgres \
		-p 127.0.0.1:$(PG_TEST_PORT):5432 -d postgres:16 >/dev/null || exit 1; \
	echo "[pg] waiting for $(PG_TEST_CONTAINER) on port $(PG_TEST_PORT)"; \
	for attempt in $$(seq 1 60); do \
		docker exec $(PG_TEST_CONTAINER) pg_isready -U postgres >/dev/null 2>&1 && exit 0; \
		sleep 0.5; \
	done; \
	echo "[pg] $(PG_TEST_CONTAINER) did not become ready" >&2; \
	exit 1

pg-test-down: ## Stop the disposable PostgreSQL
	@docker stop $(PG_TEST_CONTAINER) >/dev/null 2>&1 \
		&& echo "[pg] $(PG_TEST_CONTAINER) stopped" \
		|| echo "[pg] $(PG_TEST_CONTAINER) was not running"
