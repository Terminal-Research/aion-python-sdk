# Releasing the Aion Python SDK

One release publishes two packages from one commit on `main`, under one
version:

- `aionto-sdk` on PyPI: one wheel and one sdist, with every `aion.*`
  subpackage inside and extras that only add third-party libraries;
- `@terminal-research/aion` on npm: the `aio` CLI in `libs/aion-chat-ui`,
  which the Python package also bundles for `aion chat`.

A GitHub Release with a `v*` tag is what publishes them:
`.github/workflows/publish-python.yml` builds, checks and uploads to PyPI
automatically after the build job succeeds, and then calls
`.github/workflows/publish-aion.yml`, which publishes the npm package from
the same commit. Nothing is published from a laptop, and the repository holds
no PyPI or npm credentials: both registries trust the workflow (trusted
publishing).

## Branches

The work for the next version collects on one branch named after it,
`dev/<version>` - `dev/0.2.1` - cut from `main`:

- every task is a branch of its own from the version branch, merged back
  into it through a pull request, squashed into one commit; the pull request
  runs the full CI;
- `main` is merged into the version branch whenever `main` moves, so the
  release brings no conflicts with it;
- a fix for the released version goes to `main` through a pull request of its
  own, and reaches the version branch with the next merge of `main`;
- the release is one pull request from the version branch into `main`, merged
  with a merge commit once its CI is green; `make release` then runs on
  `main`, and the next version's branch is cut from `main` after it.

The documentation on <https://docs.aion.to>
([aion-docs-mintlify](https://github.com/Terminal-Research/aion-docs-mintlify))
follows the same scheme with a version branch of the same name: a task that
changes both repositories has a branch of the same name in each. Its version
branch goes into its `main` with a merge commit once the release is on PyPI,
never before.

## Releasing

Make sure that:

- you are on `main`, and it is what is on GitHub: `git checkout main && git pull`;
- `[project].version` in `pyproject.toml` is the version you mean to release,
  and it is not on PyPI yet: <https://pypi.org/project/aionto-sdk/#history>;
- `CHANGELOG.md` lists every client-visible change since the last final
  release under `## Unreleased`, one line each in the format `AGENTS.md`
  describes, and `libs/aion-chat-ui/CHANGELOG.md` does the same for the CLI,
  without scopes. A change to the CLI is also a change to `aion chat`, so it
  is in both changelogs;
- `make release-prepare` has run on the version, and what it changed is
  committed with it. It writes `[project].version`, as npm spells it, into
  `libs/aion-chat-ui/package.json` and its lockfile and rebuilds the CLI the
  Python package bundles (`src/aion/cli/bin/cli.mjs`), so `aion chat` and
  `aio --version` report it. When the CLI's section of the release lists a
  change, it also records the version as `aion.changedIn` in `package.json`:
  `aio` offers an update only when the latest release on npm changed the CLI
  since the installed version. For a final release it also names
  `## Unreleased` in both changelogs after the release, with the day's date:
  in `CHANGELOG.md` with the comparison to the previous final release, and in
  the CLI's without it. A CLI section with nothing under it says so:

  ```markdown
  ## [0.2.2](https://github.com/Terminal-Research/aion-python-sdk/compare/v0.2.1...v0.2.2) (2026-12-05)

  ### Bug Fixes

  * **adk:** ...
  ```

  ```markdown
  ## 0.2.2 (2026-12-05)

  No changes to the CLI; released with [aionto-sdk 0.2.2](https://pypi.org/project/aionto-sdk/0.2.2/).
  ```

  A pre-release leaves both under `## Unreleased`, so the final release's
  section covers its pre-releases too.

Then:

```bash
make release
```

It checks the version, the npm package and that a final release has its
section in both changelogs for you - the changelogs' content is yours to get
right - runs every check a release has to pass, and asks - here for a
`0.2.1` in `pyproject.toml`:

```text
Release aionto-sdk 0.2.1 and @terminal-research/aion 0.2.1 as v0.2.1 (final release). Are you sure? [y/N]
```

`y` creates the GitHub Release `v0.2.1`, which starts the workflow. Open
the run under **Actions → Release aionto-sdk and @terminal-research/aion**: the `build` job runs
first, then the `publish` job uploads to PyPI automatically if the build
succeeds, and then the `npm` job publishes to npm.
The confirmation prompt is the last manual approval before this flow starts.
PyPI never accepts the same file name twice, even after a delete or yank, and
npm never takes a version twice, so a successful upload spends the version
number for good.

Once the uploads have finished, install the new versions to check them:

```bash
pip install aionto-sdk
aion --help
npm install --global @terminal-research/aion
aio --version
```

A pre-release is a version that ends in `rc1`, `b1`, `a1` or `.dev1` -
`0.2.0rc1` - and the same command releases it; the GitHub Release is marked
as a pre-release by itself, and the npm package goes to the `next` dist-tag.
Once a final version is on PyPI, installing a pre-release takes
`pip install --pre aionto-sdk`, and on npm
`npm install --global @terminal-research/aion@next`.

To run the checks without releasing anything - on a branch, before the pull
request that sets the version - use:

```bash
make release-check
```

## Details

### What `make release` does

Both commands run `scripts/release.py`, read the version from
`pyproject.toml`, and take none. `make release` goes through four steps:

1. **Preflight.** `gh` is logged in; the working tree is clean, on `main`, and
   `HEAD` is `origin/main`; the tag `v<version>` exists neither locally nor
   on origin; no GitHub Release has that name; neither PyPI nor npm has the
   version. Any of these failing stops the run before a single check is
   started.
2. **The checks**, one Makefile target each, so any one can be run on its own:

   | Target | What it does |
   |---|---|
   | - | A final release has its section in both changelogs, and the npm package holds the version, in `package.json` and its lockfile. |
   | `make check-env` | Says the working environment is not half-installed. |
   | `make tests-unit` | Unit suite. |
   | `make lint-imports` | The layer contract between subpackages. |
   | `make chat-bundle-check` | The CLI bundled into the Python package is built from `libs/aion-chat-ui` as it is. |
   | `make tests-chat` | The CLI's own tests. |
   | `make chat-pack-check` | Packs the CLI as npm would publish it and runs the packed `aio --version`: it has to print the version. |
   | `make dist-build` | Empties `dist/`, builds the wheel and the sdist. |
   | `make dist-check` | Reads `dist/` against the packaging contract, then `twine check`. |
   | `make dist-smoke` | Installs the built files into nine clean venvs and uses each one. |
   | `make tests-scenarios-dist` | Runs the scenario suite against the built wheel in a clean venv. |

   The last four are what the release workflow itself runs, so green here
   means the release is proven except for the upload.
3. **The question.** Anything but `y` stops here. `make release YES=1` answers
   it, for a run without a terminal; without `YES=1` a run that has no
   terminal to ask on stops instead of assuming.
4. **The release.** Creates the GitHub Release `v<version>`, its tag on the
   commit the preflight found at `HEAD`: the one the checks ran on, even if
   `main` has moved on meanwhile. A pre-release version gets the pre-release
   flag by itself. Its notes are the release's sections of both changelogs -
   `## Unreleased` for a pre-release - under `## aionto-sdk <version>` and
   `## @terminal-research/aion <version>`, and the comparison with the
   previous final release; they are read before the question, so a missing
   section stops the run there.
   Publishing the release is what starts the workflow that uploads to PyPI
   and then to npm.

The release is the last thing it does. A failure anywhere before it stops the
run with the failing step named, and nothing has been spent: no tag, no
release, no version number. `make release-check` is step 2 alone.

`dist-smoke` takes a minute or two and uses whatever `python3` is on the path;
`tests-scenarios-dist` adds about half a minute on top, in an environment of the same
kind. Pin both to the version the release is built with:
`make release-check RELEASE_ARGS="--python 3.12"` (`make release` takes the
same), or `make dist-smoke SMOKE_ARGS="--python 3.12"` and
`make tests-scenarios-dist SCENARIOS_ARGS="--python 3.12"` on their own.

The same release by hand, if ever needed: `gh release create v0.2.1
--target <commit> --title v0.2.1 --notes-file <notes>`, with the full SHA of
the commit the checks passed on and the notes written as above, plus
`--prerelease` for a pre-release; or in the UI, Releases → Draft a new release
→ tag `v0.2.1` on that commit, publish.

### Version rules

The version lives in `[project].version` of the root `pyproject.toml`, and the
tag is that version with a `v` prefix. The workflow refuses to build when
the two disagree, and when the npm package holds another version. Releases up
to 0.2.0 are tagged `py-v<version>`; `v0.1.1` and `v0.1.2` are releases of the
CLI alone, from before the two packages were released together.

| Version | Tag | GitHub Release | npm version | npm dist-tag |
|---|---|---|---|---|
| `0.2.0` | `v0.2.0` | release | `0.2.0` | `latest` |
| `0.2.0rc1` | `v0.2.0rc1` | pre-release | `0.2.0-rc.1` | `next` |
| `0.2.0b1` | `v0.2.0b1` | pre-release | `0.2.0-beta.1` | `next` |
| `0.2.0a1` | `v0.2.0a1` | pre-release | `0.2.0-alpha.1` | `next` |
| `0.2.0.dev1` | `v0.2.0.dev1` | pre-release | `0.2.0-dev.1` | `next` |

npm has no spelling for a post-release (`0.2.0.post1`), an epoch (`1!0.2.0`) or
a development release of a pre-release (`0.2.0rc1.dev1`), so `make release`
refuses them: the npm package is released under the same version.

Versions follow [PEP 440](https://peps.python.org/pep-0440/): a pre-release is
`rc1`, `b1` or `a1` with no separator. `0.2.0-rc1` and `0.2.0pr1` are not
versions, and Poetry silently rewrites what it can, after which the tag no
longer matches - `make release` refuses anything that is not the canonical
spelling before it runs a single check.

Whether a version is a release or a pre-release is read off the version, and
nothing else: an `a`, `b`, `rc` or `.dev` segment makes it a pre-release, and
`pip install aionto-sdk` without `--pre` skips it once a final version exists.
There is no separate pre-release flow; the same two commands cut both.

`publish-aion.yml` has no trigger of its own: `publish-python.yml` calls it
(`workflow_call`) with the release's commit and the npm version. There is no
release of the npm package apart from an SDK release.

### Trusted publishing

PyPI's trusted publisher for `aionto-sdk` names this repository,
`publish-python.yml` and the `pypi` environment. npm's for
`@terminal-research/aion` names this repository and `publish-python.yml` as
well, with no environment: npm checks the workflow a run started from, not the
one it calls, and both the calling `npm` job and the called job hold
`id-token: write`. A package owner sets it on npmjs.com, under the package's
**Settings → Trusted publishing**. A new one expires unless a publish uses it
within two days, so set it just before the release that first needs it. A
dry run of the workflow checks it without publishing: npm gives the run a
publish token only when the setting names this repository and
`publish-python.yml`, and the dry run fails otherwise; getting the token is
not a publish, so it does not keep a new setting from expiring.

### Rehearsing the workflow

Optional, and worth it before the first release of a new version whenever the
packaging changed. **Actions → Release aionto-sdk and @terminal-research/aion
→ Run workflow**, on any branch, builds, checks and smokes on Python 3.12,
uploads the two files to the run as the `python-dist` artifact, and runs the
`npm` job with `npm publish --dry-run`, which also checks npm's trusted
publisher (see above). The `publish` job does not run on a manual dispatch,
so nothing reaches PyPI or npm and no version number is spent.

### When a release goes wrong

**A check fails locally**, or `make release` stops in its preflight or at the
question. Nothing has been spent. Fix it and re-run.

**The build job fails on the release.** No upload happened. Delete the release
and its tag, fix, release again with the same version.

**The PyPI upload succeeded and the `npm` job failed.** Re-run the run's failed
jobs: the `npm` job runs again from the same commit, and PyPI is not touched.
If it fails on the trusted publisher, fix the setting on npmjs.com first.

**The upload succeeded and the release is bad.** Yank the version on PyPI, then
release the next patch. A yanked version stays resolvable for anything that
already pinned it and disappears from fresh resolution; deleting it breaks
those pins instead. Either way the number is spent - `0.2.1` is the fix for a
bad `0.2.0`, there is no second `0.2.0`.

### What the checks are actually for

- **`dist-check`** reads `dist/` and the manifest and nothing else, so it
  inspects exactly what would be uploaded: one wheel and one sdist at the right
  version, every public import path present, no `__init__.py` at `aion/`,
  `aion/langgraph/` or `aion/adk/` (those three are namespace levels - a
  regular package there would hide the subpackages of anything else sharing the
  namespace), the bundled `cli.mjs` chat client present, the composite extras
  still being the unions they claim to be, and `twine check` over both files.
- **`dist-smoke`** installs into nine clean environments - base, `[server]`,
  `[langgraph-server]`, `[adk-server]`, both together, three partial
  combinations nobody publishes an install line for but somebody will assemble
  (`[server,langgraph-authoring]`, `[server,adk-authoring]` and the two
  authoring toolkits with no server under them), and one from the sdist - and
  uses each: imports what should be there, runs `aion --help`, asks plugin
  discovery which frameworks loaded, and asserts the libraries that extra did
  *not* buy are absent. The negative half is the point: a base install that
  quietly carries `fastapi` proves nothing.
- **`tests-scenarios-dist`** is the one check that runs the product. It installs the
  wheel with both framework extras into one more clean environment and runs
  the ordinary, in-memory `tests/scenarios` against it: a real `aion serve`
  per framework and deployment variant, driven through the proxy by an A2A
  client, asserting on what comes back over the wire. The PostgreSQL-backed
  persistence and distributed groups run in the source-checkout CI jobs.
  `dist-smoke` proves the installation is well formed; this proves an agent
  written against it still behaves. The suite is
  described in `tests/scenarios/README.md`.

TestPyPI is deliberately not part of this. Several dependencies (`a2a-sdk`,
`google-adk`, `asgi-proxy-lib`) do not exist there, so an install would need
mixed indexes and a second publisher, and would prove less than the nine local
environments already do.
