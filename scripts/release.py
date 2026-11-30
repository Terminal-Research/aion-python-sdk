#!/usr/bin/env python3
"""Prepare, check or publish a release of aionto-sdk and @terminal-research/aion.

One release publishes both: ``aionto-sdk`` to PyPI and the ``aio`` CLI in
``libs/aion-chat-ui`` to npm as ``@terminal-research/aion``, from one commit
and under one version. The version is ``[project].version`` in the root
``pyproject.toml`` and is read from there, never passed in: the tag, the
GitHub Release kind, the npm version and every check below are derived from
it. npm spells a pre-release its own way (``Version.npm``).

``prepare``
    For a final release, names ``## Unreleased`` in both changelogs after the
    release - with today's date, and in the SDK's with the comparison to the
    previous final release - and gives the CLI's the line of a release
    without changes to the CLI when it has none. Writes the npm version into
    ``libs/aion-chat-ui/package.json`` and its lockfile, and into its
    ``aion.changedIn`` when the CLI's section lists a change, and rebuilds the CLI
    bundled into the Python package (``npm run prepare:python``), so ``aion
    chat`` and ``aio --version`` report the release's version. The changes are
    committed with the version bump; ``make release-prepare`` is this.

``check``
    The local release gate - both changelogs' sections, the npm package's
    version, environment, unit tests, layer contract, the bundled CLI, the
    CLI's tests and packed ``aio --version``, build, packaging contract,
    smoke, scenarios - run in order, stopping at the first failure. Touches neither git nor GitHub, so
    it is safe to run on any branch at any time; ``make release-check`` is
    this.

``publish``
    Everything ``check`` does, preceded by a preflight over git, GitHub, PyPI
    and npm and followed by a confirmation prompt, and then one action:
    create the GitHub Release whose ``v*`` tag, put on the commit the checks
    ran on, starts ``publish-python.yml``; its notes are the release's
    sections of both changelogs. That workflow builds,
    checks and uploads to PyPI automatically when its build job succeeds,
    and then publishes the npm package from the same commit
    (``publish-aion.yml``). Nothing is uploaded from this machine, and the
    release is the last thing this script does - every step before it can
    fail without spending a tag or a version number.

``npm-version``
    Prints the npm version, after checking that the npm package holds it;
    the publishing workflow reads it from here.

Which of the two a version is - a final release or a pre-release - is read off
the version itself: an ``a``, ``b``, ``rc`` or ``.dev`` segment makes it a
pre-release, and the GitHub Release is marked as one. Nothing asks.

Run with the interpreter on the path, not through ``poetry run``: the script
only shells out to ``make``, ``git`` and ``gh`` and needs nothing from the
project's environment. Exit status is 0 when the command succeeded, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = REPO_ROOT / "pyproject.toml"
CHANGELOG = REPO_ROOT / "CHANGELOG.md"
GITHUB_URL = "https://github.com/Terminal-Research/aion-python-sdk"

PROJECT_NAME = "aionto-sdk"
RELEASE_BRANCH = "main"
TAG_PREFIX = "v"
# The prefix of the tags of releases up to 0.2.0.
LEGACY_TAG_PREFIX = "py-v"
PUBLISH_WORKFLOW = "publish-python.yml"
PYPI_JSON_URL = f"https://pypi.org/pypi/{PROJECT_NAME}/json"

NPM_PACKAGE = "@terminal-research/aion"
NPM_DIR = REPO_ROOT / "libs" / "aion-chat-ui"
NPM_MANIFEST = NPM_DIR / "package.json"
NPM_LOCKFILE = NPM_DIR / "package-lock.json"
NPM_CHANGELOG = NPM_DIR / "CHANGELOG.md"
NPM_REGISTRY_URL = f"https://registry.npmjs.org/{quote(NPM_PACKAGE, safe='@')}"

# How npm spells a PEP 440 pre-release: ``0.3.0rc1`` is ``0.3.0-rc.1``, and a
# development release ``0.3.0.dev1`` is ``0.3.0-dev.1``.
NPM_PRE_RELEASE = {"a": "alpha", "b": "beta", "rc": "rc"}

# PEP 440 in its canonical spelling, and only that: ``poetry build`` writes the
# canonical form into the file names, and the tag is the manifest's text with
# a prefix, so anything Poetry would have normalised (``0.2.0-rc1``,
# ``0.2.0.RC1``) is refused here rather than silently producing a tag that no
# longer matches the artifacts. Local versions (``+abc``) cannot be uploaded to
# PyPI and are refused for the same reason.
CANONICAL_VERSION = re.compile(
    r"""
    ^
    (?:(?P<epoch>[1-9][0-9]*)!)?
    (?P<release>(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))*)
    (?P<pre>(?:a|b|rc)(?:0|[1-9][0-9]*))?
    (?P<post>\.post(?:0|[1-9][0-9]*))?
    (?P<dev>\.dev(?:0|[1-9][0-9]*))?
    $
    """,
    re.VERBOSE,
)


class ReleaseError(Exception):
    """A condition that stops the release; its message is the whole report."""


@dataclass(frozen=True)
class Version:
    """A version the manifest may be released under, and what it implies.

    Attributes:
        text        — the version exactly as written in ``[project].version``.
        prerelease  — whether PEP 440 calls it a pre-release, which decides
                      whether the GitHub Release is flagged as one and which
                      npm dist-tag the npm package goes to.
        npm         — the same version as npm spells it: ``0.3.0rc1`` is
                      ``0.3.0-rc.1``.
    """

    text: str
    prerelease: bool
    npm: str

    @property
    def tag(self) -> str:
        """The release tag: the version with the ``v`` prefix."""
        return f"{TAG_PREFIX}{self.text}"

    @property
    def kind(self) -> str:
        """The words used for the version wherever a person reads them."""
        return "pre-release" if self.prerelease else "final release"


def parse_version(text: str) -> Version:
    """Read ``text`` as a canonical PEP 440 version.

    Args:
        text: the manifest's ``[project].version``.

    Returns:
        The version and whether it is a pre-release.

    Raises:
        ReleaseError: when ``text`` is not a version in canonical spelling,
            with the two spellings people reach for named in the message, or
            one npm cannot publish under the same version: a post-release,
            an epoch, or a pre-release of a development release.
    """
    match = CANONICAL_VERSION.match(text)
    if match is None:
        raise ReleaseError(
            f"[project].version {text!r} is not a canonical PEP 440 version: "
            "a pre-release is written 0.2.0rc1, 0.2.0b1 or 0.2.0a1 - no separator, "
            "no 'pr', no local suffix"
        )
    if match.group("epoch") or match.group("post") or (match.group("pre") and match.group("dev")):
        raise ReleaseError(
            f"[project].version {text!r} has no npm spelling: the npm package is released under "
            "the same version, so an epoch, a post-release and a development release of a "
            "pre-release cannot be released - use a final, a, b, rc or .dev version"
        )
    prerelease = match.group("pre") is not None or match.group("dev") is not None
    return Version(text=text, prerelease=prerelease, npm=_npm_spelling(match))


def _npm_spelling(match: re.Match[str]) -> str:
    """The semver npm publishes a canonical PEP 440 version under."""
    pre = match.group("pre")
    if pre:
        kind = re.match(r"[a-z]+", pre).group(0)
        return f"{match.group('release')}-{NPM_PRE_RELEASE[kind]}.{pre[len(kind):]}"
    dev = match.group("dev")
    if dev:
        return f"{match.group('release')}-dev.{dev[len('.dev'):]}"
    return match.group("release")


def read_version(manifest: Path = MANIFEST) -> Version:
    """Read and parse the version from the root manifest."""
    with manifest.open("rb") as handle:
        text = tomllib.load(handle)["project"]["version"]
    return parse_version(text)


# --- the npm package ----------------------------------------------------------


def npm_manifest_versions(manifest: Path = NPM_MANIFEST, lockfile: Path = NPM_LOCKFILE) -> dict[str, str]:
    """The version each place the npm package records it holds, by place."""
    package = json.loads(manifest.read_text())
    lock = json.loads(lockfile.read_text())
    return {
        manifest.name: package.get("version", ""),
        lockfile.name: lock.get("version", ""),
        f"{lockfile.name} (root package)": lock.get("packages", {}).get("", {}).get("version", ""),
    }


def check_npm_package(
    version: Version, manifest: Path = NPM_MANIFEST, lockfile: Path = NPM_LOCKFILE
) -> None:
    """Check that the npm package holds the release's version, in its manifest and its lockfile.

    Raises:
        ReleaseError: naming every place that holds another version.
    """
    wrong = {
        place: held
        for place, held in npm_manifest_versions(manifest, lockfile).items()
        if held != version.npm
    }
    if wrong:
        found = ", ".join(f"{place} has {held or 'none'}" for place, held in wrong.items())
        raise ReleaseError(
            f"the npm package is not at {version.npm}, the npm spelling of {version.text}: "
            f"{found} - run `make release-prepare` and commit what it changes"
        )


def _shown(path: Path) -> str:
    """``path`` as a person reads it: relative to the repository when it is inside."""
    return str(path.relative_to(REPO_ROOT)) if path.is_relative_to(REPO_ROOT) else str(path)


# --- the changelogs -----------------------------------------------------------
#
# Each package keeps its changes under ``## Unreleased`` until a final release
# names the section: ``## [0.2.1](<comparison>) (2026-12-01)`` in the SDK's
# changelog and ``## 0.2.1 (2026-12-01)`` in the CLI's. A pre-release leaves
# both under ``## Unreleased``, so the final release's section covers its
# pre-releases too. ``make release-prepare`` names them.

_DATE = r"\(\d{4}-\d{2}-\d{2}\)"
_ANY_SECTION = re.compile(r"^## ", re.MULTILINE)
_UNRELEASED = re.compile(r"^## Unreleased[ \t]*$", re.MULTILINE)


@dataclass(frozen=True)
class Section:
    """One ``## `` section of a changelog.

    Attributes:
        start  — where its heading line starts.
        body   — where its body starts: right after the heading line.
        end    — where the next section starts, or the end of the text.
    """

    start: int
    body: int
    end: int

    def text_of(self, text: str) -> str:
        """The section's body in ``text``, without the blank lines around it."""
        return text[self.body : self.end].strip()


def find_section(text: str, heading: re.Pattern[str]) -> Section | None:
    """The first section of ``text`` whose heading line matches ``heading``."""
    match = heading.search(text)
    if match is None:
        return None
    following = _ANY_SECTION.search(text, match.end())
    return Section(match.start(), match.end(), following.start() if following else len(text))


def sdk_heading(version: Version) -> re.Pattern[str]:
    """The heading of a final release in the SDK's changelog, with or without its comparison link."""
    number = re.escape(version.text)
    return re.compile(rf"^## (?:\[{number}\]\([^)]*\)|{number}) {_DATE}$", re.MULTILINE)


def npm_heading(version: Version) -> re.Pattern[str]:
    """The heading of a final release in the CLI's changelog."""
    return re.compile(rf"^## {re.escape(version.npm)} {_DATE}$", re.MULTILINE)


def no_cli_changes(version: Version) -> str:
    """What the CLI's section says when a release does not change the CLI."""
    return (
        f"No changes to the CLI; released with [{PROJECT_NAME} {version.text}]"
        f"(https://pypi.org/project/{PROJECT_NAME}/{version.text}/)."
    )


def name_sdk_section(text: str, version: Version, previous_tag: str | None, today: str) -> str:
    """Name the SDK changelog's ``## Unreleased`` after a final release.

    The heading links the comparison with the previous final release's tag,
    when there is one. A pre-release, or a section already named, leaves the
    text as it is.

    Raises:
        ReleaseError: when a final release has neither its section nor ``## Unreleased``.
    """
    if version.prerelease or find_section(text, sdk_heading(version)):
        return text
    unreleased = find_section(text, _UNRELEASED)
    if unreleased is None:
        raise ReleaseError(f"{_shown(CHANGELOG)} has neither '## Unreleased' nor a section for {version.text}")
    if previous_tag:
        heading = f"## [{version.text}]({GITHUB_URL}/compare/{previous_tag}...{version.tag}) ({today})"
    else:
        heading = f"## {version.text} ({today})"
    return text[: unreleased.start] + heading + text[unreleased.body :]


def name_npm_section(text: str, version: Version, today: str) -> str:
    """Name the CLI changelog's ``## Unreleased`` after a final release.

    An empty ``## Unreleased`` becomes the section of a release without
    changes to the CLI. A pre-release, or a section already named, leaves the
    text as it is.

    Raises:
        ReleaseError: when a final release has neither its section nor ``## Unreleased``.
    """
    if version.prerelease or find_section(text, npm_heading(version)):
        return text
    unreleased = find_section(text, _UNRELEASED)
    if unreleased is None:
        raise ReleaseError(f"{_shown(NPM_CHANGELOG)} has neither '## Unreleased' nor a section for {version.npm}")
    heading = f"## {version.npm} ({today})"
    if unreleased.text_of(text):
        return text[: unreleased.start] + heading + text[unreleased.body :]
    following = "\n" if unreleased.end < len(text) else ""
    return f"{text[: unreleased.start]}{heading}\n\n{no_cli_changes(version)}\n{following}{text[unreleased.end :]}"


def changes_the_cli(version: Version, npm_text: str) -> bool:
    """Whether ``version``'s section of the CLI's changelog lists a change.

    The section is the one named after a final release, and ``## Unreleased``
    for a pre-release.
    """
    section = find_section(npm_text, _UNRELEASED if version.prerelease else npm_heading(version))
    body = section.text_of(npm_text) if section else ""
    return bool(body) and not body.startswith("No changes to the CLI")


def check_changelog(version: Version, changelog: Path = CHANGELOG) -> None:
    """Check that a final release has its section in the SDK's changelog.

    Raises:
        ReleaseError: when a final release has no ``## [<version>](...) (<date>)`` section.
    """
    if version.prerelease or find_section(changelog.read_text(), sdk_heading(version)):
        return
    raise ReleaseError(
        f"{_shown(changelog)} has no section for {version.text}: run `make release-prepare`, "
        "which names '## Unreleased' after the release, and commit what it changes"
    )


def check_npm_changelog(version: Version, changelog: Path = NPM_CHANGELOG) -> None:
    """Check that a final release has its section in the npm package's changelog.

    Raises:
        ReleaseError: when a final release has no ``## <version> (<date>)`` section.
    """
    if version.prerelease or find_section(changelog.read_text(), npm_heading(version)):
        return
    raise ReleaseError(
        f"{_shown(changelog)} has no section '## {version.npm} (YYYY-MM-DD)': run "
        "`make release-prepare`, which names '## Unreleased' after the release, and commit "
        "what it changes"
    )


def release_notes(version: Version, sdk_text: str, npm_text: str, previous_tag: str | None) -> str:
    """The GitHub Release's notes: the release's sections of both changelogs.

    A final release takes the sections named after it, a pre-release the
    ``## Unreleased`` ones - what it carries since the previous final release.
    A section without changes says so. The notes end with the comparison to
    the previous final release, when there is one.

    Raises:
        ReleaseError: when a final release has no section in a changelog.
    """

    def body(text: str, path: Path, heading: re.Pattern[str], number: str) -> str:
        section = find_section(text, _UNRELEASED if version.prerelease else heading)
        if section is None:
            if version.prerelease:
                return ""
            raise ReleaseError(f"{_shown(path)} has no section for {number}: run `make release-prepare`")
        return section.text_of(text)

    sdk = body(sdk_text, CHANGELOG, sdk_heading(version), version.text)
    npm = body(npm_text, NPM_CHANGELOG, npm_heading(version), version.npm)
    if not npm or npm.startswith("No changes to the CLI"):
        npm = "No changes to the CLI."
    parts = [
        f"## {PROJECT_NAME} {version.text}",
        sdk or "No changes.",
        f"## {NPM_PACKAGE} {version.npm}",
        npm,
    ]
    if previous_tag:
        parts.append(f"**Full Changelog**: {GITHUB_URL}/compare/{previous_tag}...{version.tag}")
    return "\n\n".join(parts) + "\n"


def read_release_notes(version: Version) -> str:
    """The notes of ``version``'s GitHub Release, read from the changelogs and origin's tags."""
    return release_notes(
        version, CHANGELOG.read_text(), NPM_CHANGELOG.read_text(), previous_release_tag(version)
    )


def previous_release_tag(version: Version) -> str | None:
    """The tag of the newest final release before ``version``, as origin has it.

    Releases up to 0.2.0 are tagged ``py-v<version>``, later ones
    ``v<version>``; both are read. A pre-release compares with the final
    release before it, as its notes cover everything since that one.
    """
    release = _release_numbers(version.text)
    found: list[tuple[tuple[int, ...], str]] = []
    for line in capture(["git", "ls-remote", "--tags", "--refs", "origin"]).splitlines():
        tag = line.rsplit("refs/tags/", 1)[-1]
        prefix = next((p for p in (TAG_PREFIX, LEGACY_TAG_PREFIX) if tag.startswith(p)), None)
        if prefix is None or not re.fullmatch(r"\d+(?:\.\d+)*", tag[len(prefix) :]):
            continue
        numbers = _release_numbers(tag[len(prefix) :])
        if numbers < release:
            found.append((numbers, tag))
    return max(found)[1] if found else None


def _release_numbers(text: str) -> tuple[int, ...]:
    """The release segment of a version, ``0.2.1rc1`` → ``(0, 2, 1)``, padded for comparison."""
    numbers = tuple(int(part) for part in re.match(r"\d+(?:\.\d+)*", text).group(0).split("."))
    return numbers + (0,) * (4 - len(numbers))


def npm_has_version(version: Version) -> bool:
    """Whether npm already lists ``version`` for the npm package.

    A package npm does not know answers 404 and that is "no". Any other
    failure to reach npm is an error, as for PyPI.
    """
    request = urllib.request.Request(NPM_REGISTRY_URL, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return False
        raise ReleaseError(f"npm answered {error.code} for {NPM_REGISTRY_URL}") from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise ReleaseError(f"could not reach npm at {NPM_REGISTRY_URL}: {error}") from error
    return version.npm in payload.get("versions", {})


# --- running things -----------------------------------------------------------


def say(message: str) -> None:
    """Print a line of progress, flushed so it lands before subprocess output."""
    print(message, flush=True)


def run_step(name: str, argv: list[str], cwd: Path = REPO_ROOT) -> None:
    """Run one step of the gate, letting its output through.

    Args:
        name: what the step is called in progress lines and in the failure.
        argv: the command to run.
        cwd: where to run it; the repository root unless given.

    Raises:
        ReleaseError: when the command exits non-zero.
    """
    say(f"\n==> {name}: {' '.join(argv)}")
    completed = subprocess.run(argv, cwd=cwd)
    if completed.returncode != 0:
        raise ReleaseError(f"step '{name}' failed with exit status {completed.returncode}")


def capture(argv: list[str]) -> str:
    """Run a command for its stdout, stripped; non-zero exit is an error."""
    completed = subprocess.run(argv, cwd=REPO_ROOT, capture_output=True, text=True)
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise ReleaseError(f"`{' '.join(argv)}` failed: {detail}")
    return completed.stdout.strip()


def succeeds(argv: list[str]) -> bool:
    """Whether a command exits zero; its output is discarded."""
    completed = subprocess.run(argv, cwd=REPO_ROOT, capture_output=True, text=True)
    return completed.returncode == 0


# --- the gate -----------------------------------------------------------------


def make(target: str, *assignments: str) -> list[str]:
    """The argv for one Makefile target, with optional ``VAR=value`` pairs."""
    return ["make", "-C", str(REPO_ROOT), "--no-print-directory", target, *assignments]


def run_gate(version: Version, python: str | None) -> None:
    """Run the release checks in order; the first failure stops the run.

    The changelogs and the npm package's version come first, read here; the other
    steps are the Makefile's own targets, so what this runs and what a
    developer runs by hand are the same commands with the same definitions.

    The last step is the only one that runs the product rather than reading
    it: the scenario suite against the wheel the two steps above just built
    and checked.

    Args:
        version: the version being released.
        python: interpreter for the clean environments, as ``smoke.py
            --python`` takes it (``3.12``, ``python3.12`` or a path); ``None``
            means the interpreter running this script.
    """
    say(f"\n==> changelogs and npm package: {NPM_PACKAGE} {version.npm}")
    check_changelog(version)
    check_npm_package(version)
    check_npm_changelog(version)
    run_step("environment", make("check-env"))
    run_step("unit tests", make("tests-unit"))
    run_step("layer contract", make("lint-imports"))
    run_step("bundled CLI", make("chat-bundle-check"))
    run_step("CLI tests", make("tests-chat"))
    run_step("packed CLI", make("chat-pack-check"))
    run_step("build", make("dist-build"))
    run_step("packaging contract", make("dist-check"))
    smoke_args = [f"SMOKE_ARGS=--python {python}"] if python else []
    run_step("smoke", make("dist-smoke", *smoke_args))
    scenario_args = [f"SCENARIOS_ARGS=--python {python}"] if python else []
    run_step("scenarios", make("tests-scenarios-dist", *scenario_args))


# --- preflight ----------------------------------------------------------------


def pypi_has_version(version: Version) -> bool:
    """Whether PyPI already lists ``version`` for the project.

    A project with no releases yet answers 404 and that is "no". Any other
    failure to reach PyPI is an error rather than a "no": a release created
    while the answer is unknown could spend a tag on a version that is taken.
    """
    request = urllib.request.Request(PYPI_JSON_URL, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return False
        raise ReleaseError(f"PyPI answered {error.code} for {PYPI_JSON_URL}") from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise ReleaseError(f"could not reach PyPI at {PYPI_JSON_URL}: {error}") from error
    return version.text in payload.get("releases", {})


@dataclass(frozen=True)
class Source:
    """The state a release is cut from, as the preflight found it.

    Attributes:
        commit    — the full SHA of ``HEAD``, which was ``origin/main`` when the
                    preflight ran: the commit the gate checks and the tag
                    lands on.
        repo_url  — the repository's URL on GitHub, for the closing hint.
    """

    commit: str
    repo_url: str


def preflight(version: Version) -> Source:
    """Check everything that must hold before a release is created.

    The checks are ordered from cheapest to slowest, and every one of them is
    about the state the release would be cut from: the tools, the working
    tree, the branch, the tag and the version number.

    Args:
        version: the version about to be released.

    Returns:
        The commit the release is cut from and the repository's URL.

    Raises:
        ReleaseError: naming the first condition that does not hold.
    """
    say("==> preflight")

    for tool in ("git", "gh", "make"):
        if shutil.which(tool) is None:
            raise ReleaseError(f"`{tool}` is not on the PATH")
    if not succeeds(["gh", "auth", "status"]):
        raise ReleaseError("`gh` is not logged in: run `gh auth login`")
    repo_url = capture(["gh", "repo", "view", "--json", "url", "--jq", ".url"])
    say(f"    gh: authenticated, repository {repo_url}")

    if capture(["git", "status", "--porcelain", "--untracked-files=no"]):
        raise ReleaseError("the working tree has uncommitted changes")
    branch = capture(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    if branch != RELEASE_BRANCH:
        raise ReleaseError(f"releases are cut from {RELEASE_BRANCH}; the checkout is on {branch}")
    capture(["git", "fetch", "--quiet", "origin", RELEASE_BRANCH])
    head = capture(["git", "rev-parse", "HEAD"])
    remote_head = capture(["git", "rev-parse", f"origin/{RELEASE_BRANCH}"])
    if head != remote_head:
        raise ReleaseError(
            f"HEAD ({head[:12]}) is not origin/{RELEASE_BRANCH} ({remote_head[:12]}): "
            "pull, or push, so that the tag lands on what is on GitHub"
        )
    say(f"    git: clean, on {RELEASE_BRANCH} at {head[:12]}, in sync with origin")

    tag = version.tag
    if succeeds(["git", "rev-parse", "--quiet", "--verify", f"refs/tags/{tag}"]):
        raise ReleaseError(f"tag {tag} already exists locally")
    if capture(["git", "ls-remote", "--tags", "origin", f"refs/tags/{tag}"]):
        raise ReleaseError(f"tag {tag} already exists on origin")
    if succeeds(["gh", "release", "view", tag]):
        raise ReleaseError(f"GitHub Release {tag} already exists")
    say(f"    tag: {tag} is free")

    if pypi_has_version(version):
        raise ReleaseError(
            f"{PROJECT_NAME} {version.text} is already on PyPI; a version number is "
            "spent for good - bump [project].version and release the next one"
        )
    say(f"    pypi: {PROJECT_NAME} {version.text} is not published")

    if npm_has_version(version):
        raise ReleaseError(
            f"{NPM_PACKAGE} {version.npm} is already on npm; the two packages are released "
            "under one version - bump [project].version and release the next one"
        )
    say(f"    npm: {NPM_PACKAGE} {version.npm} is not published")
    return Source(commit=head, repo_url=repo_url)


# --- confirmation -------------------------------------------------------------


def confirm(version: Version, assume_yes: bool) -> None:
    """Ask before the one irreversible step, unless told not to.

    Args:
        version: what would be released, so the prompt says it.
        assume_yes: skip the prompt - for a terminal-less run that has decided
            already. Without it, a run that has no terminal to ask on is an
            error, not a silent yes.

    Raises:
        ReleaseError: when the answer is anything but yes, or when there is
            no terminal and ``assume_yes`` was not given.
    """
    if assume_yes:
        say(f"\n--yes given: releasing {version.text} without asking")
        return
    if not sys.stdin.isatty():
        raise ReleaseError("no terminal to confirm on; pass --yes to release non-interactively")
    prompt = (
        f"\nRelease {PROJECT_NAME} {version.text} and {NPM_PACKAGE} {version.npm} "
        f"as {version.tag} ({version.kind}). Are you sure? [y/N] "
    )
    answer = input(prompt).strip().lower()
    if answer not in ("y", "yes"):
        raise ReleaseError("not confirmed; nothing was released")


# --- commands -----------------------------------------------------------------


def announce(version: Version) -> None:
    """Print the version and what it will be released as."""
    say(
        f"{PROJECT_NAME} {version.text} and {NPM_PACKAGE} {version.npm}: "
        f"tag {version.tag}, {version.kind}"
    )


def command_prepare(args: argparse.Namespace) -> None:
    """``prepare``: name the changelogs' sections, give the npm package the version, rebuild the bundled CLI."""
    version = read_version()
    announce(version)
    if not version.prerelease:
        previous_tag = previous_release_tag(version)
        today = date.today().isoformat()
        CHANGELOG.write_text(name_sdk_section(CHANGELOG.read_text(), version, previous_tag, today))
        NPM_CHANGELOG.write_text(name_npm_section(NPM_CHANGELOG.read_text(), version, today))
        say(f"    changelogs: the sections of {version.text} are named, compared with {previous_tag or 'nothing'}")
    run_step(
        "npm version",
        ["npm", "version", version.npm, "--no-git-tag-version", "--allow-same-version"],
        cwd=NPM_DIR,
    )
    # `aio` offers an update only when the latest release changed the CLI
    # since the installed version: the release that last changed it is
    # `aion.changedIn` of the manifest npm serves.
    if changes_the_cli(version, NPM_CHANGELOG.read_text()):
        run_step("CLI changed in", ["npm", "pkg", "set", f"aion.changedIn={version.npm}"], cwd=NPM_DIR)
    run_step("CLI dependencies", make(f"{NPM_DIR.relative_to(REPO_ROOT)}/node_modules/.package-lock.json"))
    run_step("bundled CLI", ["npm", "run", "prepare:python"], cwd=NPM_DIR)
    say(
        f"\n{NPM_PACKAGE} is at {version.npm}, and the bundled CLI is rebuilt; commit "
        f"{_shown(NPM_MANIFEST)}, {_shown(NPM_LOCKFILE)}, src/aion/cli/bin/cli.mjs and, "
        f"for a final release, {_shown(CHANGELOG)} and {_shown(NPM_CHANGELOG)} with the version"
    )


def command_check(args: argparse.Namespace) -> None:
    """``check``: run the gate and report; nothing else."""
    version = read_version()
    announce(version)
    run_gate(version, args.python)
    say(f"\nrelease check passed for {version.text}; nothing was published")


def command_npm_version(args: argparse.Namespace) -> None:
    """``npm-version``: print the npm version once the npm package is checked to hold it."""
    version = read_version()
    check_npm_package(version)
    print(version.npm)


def command_publish(args: argparse.Namespace) -> None:
    """``publish``: preflight, gate, notes, confirm, create the release."""
    version = read_version()
    announce(version)
    source = preflight(version)
    run_gate(version, args.python)
    notes = read_release_notes(version)
    confirm(version, args.yes)

    # The checked commit, not the branch: main can move while the gate runs,
    # and a branch name would put the tag on whatever its tip is by then.
    with tempfile.TemporaryDirectory() as scratch:
        notes_file = Path(scratch) / "notes.md"
        notes_file.write_text(notes)
        argv = [
            "gh", "release", "create", version.tag,
            "--target", source.commit,
            "--title", version.tag,
            "--notes-file", str(notes_file),
        ]
        if version.prerelease:
            argv.append("--prerelease")
        run_step("create release", argv)

    say(
        f"\n{version.tag} is published as a GitHub Release. The workflow "
        f"'{PUBLISH_WORKFLOW}' is now building and checking it; if the build "
        f"succeeds, the workflow uploads to PyPI and then publishes {NPM_PACKAGE} "
        f"{version.npm} to npm:\n"
        f"    {source.repo_url}/actions/workflows/{PUBLISH_WORKFLOW}\n"
        "A successful upload spends the version number for good - PyPI never "
        "takes a file name twice. If only the npm job fails, re-run its failed "
        "jobs: the PyPI upload is not repeated."
    )


def build_parser() -> argparse.ArgumentParser:
    """The command line: prepare, check, publish and npm-version."""
    parser = argparse.ArgumentParser(
        prog="release.py",
        description="Prepare, check or publish a release of aionto-sdk and @terminal-research/aion.",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    prepare = subcommands.add_parser(
        "prepare",
        help="give the npm package the release's version and rebuild the bundled CLI",
        description="Write [project].version, in npm's spelling, into the npm package and its "
        "lockfile, and rebuild the CLI bundled into the Python package.",
    )
    prepare.set_defaults(handler=command_prepare)

    def add_python(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument(
            "--python",
            help="interpreter for the smoke environments: 3.12, python3.12 or a path "
            "(default: the interpreter running this script)",
        )

    check = subcommands.add_parser(
        "check",
        help="run the release checks; publish nothing",
        description="Run the npm package, environment, tests, layer, CLI, build, packaging, "
        "smoke and scenario checks in order. Touches neither git nor GitHub.",
    )
    add_python(check)
    check.set_defaults(handler=command_check)

    publish = subcommands.add_parser(
        "publish",
        help="check, confirm, and create the GitHub Release that publishes to PyPI and npm",
        description="Preflight git, GitHub, PyPI and npm, run the checks, ask, then "
        "create the v* GitHub Release that starts the publishing workflow.",
    )
    add_python(publish)
    publish.add_argument(
        "--yes",
        action="store_true",
        help="do not ask for confirmation (for a run without a terminal)",
    )
    publish.set_defaults(handler=command_publish)

    npm_version = subcommands.add_parser(
        "npm-version",
        help="print the npm version, once the npm package holds it",
        description="Print [project].version as npm spells it, after checking that the npm "
        "package's manifest and lockfile hold it.",
    )
    npm_version.set_defaults(handler=command_npm_version)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point: dispatch to the subcommand and turn failures into exit 1."""
    args = build_parser().parse_args(argv)
    try:
        args.handler(args)
    except ReleaseError as error:
        print(f"\nrelease: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nrelease: interrupted; nothing was released", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
