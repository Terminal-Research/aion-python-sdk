"""scripts/release.py, the two-command release flow.

Nothing here runs ``make``, ``git`` or ``gh``: every subprocess is recorded
by a stand-in, so what is tested is the decisions the script makes - what a
version means, in which order the steps run, where a failure stops the run,
and that the release is created last and only after a yes.
"""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import urllib.error
from datetime import date
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "release.py"


def _load_release():
    """Import the script by path: scripts/ is not an importable package."""
    spec = importlib.util.spec_from_file_location("release", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    # Registered before executing: a dataclass under `from __future__ import
    # annotations` looks its module up in sys.modules to resolve field types.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


release = _load_release()

# The real checks of the npm package, kept before ``npm_package_ready``
# replaces them for the tests that run the gate.
CHECK_CHANGELOG = release.check_changelog
CHECK_NPM_PACKAGE = release.check_npm_package
CHECK_NPM_CHANGELOG = release.check_npm_changelog


@pytest.fixture(autouse=True)
def npm_package_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """The changelogs and the npm package hold whatever version a test releases: the gate's own checks read the repository's files."""
    monkeypatch.setattr(release, "check_changelog", lambda version: None)
    monkeypatch.setattr(release, "read_release_notes", lambda version: f"notes of {version.text}\n")
    monkeypatch.setattr(release, "check_npm_package", lambda version: None)
    monkeypatch.setattr(release, "check_npm_changelog", lambda version: None)


# --- versions -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "prerelease"),
    [
        ("0.1.0", False),
        ("1.2.3", False),
        ("0.1.0rc1", True),
        ("0.1.0b2", True),
        ("0.1.0a0", True),
        ("0.2.0.dev3", True),
    ],
)
def test_prerelease_is_read_off_the_version(text: str, prerelease: bool) -> None:
    version = release.parse_version(text)
    assert version.text == text
    assert version.prerelease is prerelease
    assert version.tag == f"v{text}"
    assert version.kind == ("pre-release" if prerelease else "final release")


@pytest.mark.parametrize(
    "text",
    [
        "0.2.0-rc1",  # separator: Poetry would normalise it, the tag would not match
        "0.2.0pr1",  # not a PEP 440 pre-release label at all
        "0.2.0.RC1",  # uppercase, again non-canonical
        "0.2.0+local",  # local versions cannot be uploaded to PyPI
        "01.2.0",  # leading zero
        "v0.2.0",
        "",
        "0.2.0rc",
    ],
)
def test_non_canonical_versions_are_refused(text: str) -> None:
    with pytest.raises(release.ReleaseError, match="canonical PEP 440"):
        release.parse_version(text)


@pytest.mark.parametrize(
    ("text", "npm"),
    [
        ("0.2.1", "0.2.1"),
        ("1.0", "1.0"),
        ("0.3.0rc1", "0.3.0-rc.1"),
        ("0.3.0b2", "0.3.0-beta.2"),
        ("0.3.0a0", "0.3.0-alpha.0"),
        ("0.3.0.dev4", "0.3.0-dev.4"),
    ],
)
def test_npm_spells_the_version_its_own_way(text: str, npm: str) -> None:
    assert release.parse_version(text).npm == npm


@pytest.mark.parametrize("text", ["0.1.0.post1", "2!1.0", "0.2.0rc1.dev1"])
def test_a_version_npm_cannot_spell_is_refused(text: str) -> None:
    """The npm package is released under the same version, and npm has no spelling for these."""
    with pytest.raises(release.ReleaseError, match="no npm spelling"):
        release.parse_version(text)


def test_version_is_read_from_the_manifest(tmp_path: Path) -> None:
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text('[project]\nname = "aionto-sdk"\nversion = "0.3.0rc2"\n')
    version = release.read_version(manifest)
    assert version == release.Version(text="0.3.0rc2", prerelease=True, npm="0.3.0-rc.2")


def test_the_real_manifest_holds_a_releasable_version() -> None:
    """The check `make release` starts with, on the manifest as committed."""
    version = release.read_version()

    assert isinstance(version, release.Version)
    assert version.text


VERSION = release.parse_version("0.2.0")


# --- recording subprocesses ---------------------------------------------------


class Recorder:
    """A stand-in for ``subprocess.run`` that records argv and scripts exits.

    ``fail_on`` names a substring; the first command whose argv contains it
    exits 1 and every command after it is a test failure, because the script
    must have stopped.
    """

    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[list[str]] = []
        self.fail_on = fail_on
        self.failed = False

    def __call__(self, argv, **kwargs):  # noqa: ANN001 - subprocess.run's shape
        assert not self.failed, f"ran {argv} after a failing step"
        self.calls.append(list(argv))
        if "--notes-file" in argv:
            self._notes = Path(argv[argv.index("--notes-file") + 1]).read_text()
        code = 0
        if self.fail_on is not None and any(self.fail_on in part for part in argv):
            self.failed = True
            code = 1
        return subprocess.CompletedProcess(argv, code, stdout="", stderr="")

    @property
    def notes(self) -> str | None:
        """What the notes file of the created release held when ``gh`` ran."""
        return getattr(self, "_notes", None)

    def targets(self) -> list[str]:
        """The Makefile targets that were run, in order."""
        return [call[4] for call in self.calls if call[:1] == ["make"]]


GATE_TARGETS = [
    "check-env",
    "tests-unit",
    "lint-imports",
    "chat-bundle-check",
    "tests-chat",
    "chat-pack-check",
    "dist-build",
    "dist-check",
    "dist-smoke",
    "tests-scenarios-dist",
]


def test_gate_runs_the_make_targets_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = Recorder()
    monkeypatch.setattr(release.subprocess, "run", recorder)
    release.run_gate(VERSION, python=None)
    assert recorder.targets() == GATE_TARGETS
    assert all(call[:4] == ["make", "-C", str(release.REPO_ROOT), "--no-print-directory"]
               for call in recorder.calls)
    # No interpreter asked for, no variable assignment on either of the two
    # targets that take one.
    assert recorder.calls[-2][-1] == "dist-smoke"
    assert recorder.calls[-1][-1] == "tests-scenarios-dist"


def test_gate_passes_the_interpreter_through_to_both_clean_environments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(release.subprocess, "run", recorder)
    release.run_gate(VERSION, python="3.12")
    assert recorder.calls[-2][-2:] == ["dist-smoke", "SMOKE_ARGS=--python 3.12"]
    assert recorder.calls[-1][-2:] == ["tests-scenarios-dist", "SCENARIOS_ARGS=--python 3.12"]


def test_gate_stops_at_the_first_failing_step(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = Recorder(fail_on="lint-imports")
    monkeypatch.setattr(release.subprocess, "run", recorder)
    with pytest.raises(release.ReleaseError, match="step 'layer contract' failed"):
        release.run_gate(VERSION, python=None)
    assert recorder.targets() == ["check-env", "tests-unit", "lint-imports"]


# --- confirmation -------------------------------------------------------------


def test_yes_skips_the_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("prompted despite --yes"))
    result = release.confirm(VERSION, assume_yes=True)
    assert result is None


def test_without_a_terminal_the_prompt_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))  # not a tty, even with a yes queued
    with pytest.raises(release.ReleaseError, match="--yes"):
        release.confirm(VERSION, assume_yes=False)


@pytest.mark.parametrize("answer", ["", "n", "N", "no", "yes please", "  "])
def test_anything_but_yes_stops_the_release(monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: answer)
    with pytest.raises(release.ReleaseError, match="not confirmed"):
        release.confirm(VERSION, assume_yes=False)


@pytest.mark.parametrize("answer", ["y", "Y", "yes", " YES "])
def test_yes_in_any_spelling_confirms(monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    prompts: list[str] = []
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or answer)
    release.confirm(release.parse_version("0.2.0rc1"), assume_yes=False)
    assert prompts == [
        "\nRelease aionto-sdk 0.2.0rc1 and @terminal-research/aion 0.2.0-rc.1 as v0.2.0rc1 "
        "(pre-release). Are you sure? [y/N] "
    ]


# --- PyPI ---------------------------------------------------------------------


class FakeResponse(io.BytesIO):
    """What ``urlopen`` returns: a readable that is also a context manager."""

    def __enter__(self):
        return self

    def __exit__(self, *exc_info) -> None:  # noqa: ANN002 - context manager's shape
        self.close()


def test_pypi_reports_a_published_version(monkeypatch: pytest.MonkeyPatch) -> None:
    body = json.dumps({"releases": {"0.1.0rc1": [], "0.1.0rc2": []}}).encode()
    monkeypatch.setattr(release.urllib.request, "urlopen", lambda *a, **k: FakeResponse(body))
    assert release.pypi_has_version(release.parse_version("0.1.0rc2")) is True
    assert release.pypi_has_version(release.parse_version("0.1.0")) is False


def test_a_project_with_no_releases_is_not_published(monkeypatch: pytest.MonkeyPatch) -> None:
    def not_found(*args, **kwargs):  # noqa: ANN002, ANN003
        raise urllib.error.HTTPError("https://pypi.org", 404, "Not Found", None, None)

    monkeypatch.setattr(release.urllib.request, "urlopen", not_found)
    assert release.pypi_has_version(VERSION) is False


def test_an_unreachable_pypi_is_an_error_not_a_no(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreachable(*args, **kwargs):  # noqa: ANN002, ANN003
        raise urllib.error.URLError("no route to host")

    monkeypatch.setattr(release.urllib.request, "urlopen", unreachable)
    with pytest.raises(release.ReleaseError, match="could not reach PyPI"):
        release.pypi_has_version(VERSION)


# --- the commands -------------------------------------------------------------

SOURCE = release.Source(commit="0123456789abcdef0123456789abcdef01234567", repo_url="https://x")


def test_check_runs_the_gate_and_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = Recorder()
    monkeypatch.setattr(release.subprocess, "run", recorder)
    monkeypatch.setattr(release, "read_version", lambda: VERSION)
    monkeypatch.setattr(release, "preflight", lambda v: pytest.fail("check ran preflight"))
    assert release.main(["check"]) == 0
    assert recorder.targets() == GATE_TARGETS
    assert all(call[0] == "make" for call in recorder.calls)


def test_publish_runs_preflight_gate_prompt_then_creates_the_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    recorder = Recorder()
    monkeypatch.setattr(release.subprocess, "run", recorder)
    monkeypatch.setattr(release, "read_version", lambda: release.parse_version("0.2.0rc1"))
    monkeypatch.setattr(release, "preflight", lambda v: order.append("preflight") or SOURCE)
    monkeypatch.setattr(release, "confirm", lambda v, yes: order.append(f"confirm yes={yes}"))

    assert release.main(["publish"]) == 0

    assert order == ["preflight", "confirm yes=False"]
    assert recorder.targets() == GATE_TARGETS
    assert recorder.calls[-1][:9] == [
        "gh", "release", "create", "v0.2.0rc1",
        "--target", SOURCE.commit, "--title", "v0.2.0rc1", "--notes-file",
    ]
    assert recorder.calls[-1][10:] == ["--prerelease"]
    assert recorder.notes == "notes of 0.2.0rc1\n"


def test_a_final_version_is_not_flagged_as_a_prerelease(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = Recorder()
    monkeypatch.setattr(release.subprocess, "run", recorder)
    monkeypatch.setattr(release, "read_version", lambda: VERSION)
    monkeypatch.setattr(release, "preflight", lambda v: SOURCE)
    monkeypatch.setattr(release, "confirm", lambda v, yes: None)
    assert release.main(["publish", "--yes"]) == 0
    assert recorder.calls[-1][:4] == ["gh", "release", "create", "v0.2.0"]
    assert "--prerelease" not in recorder.calls[-1]


def test_a_refused_prompt_creates_nothing(monkeypatch: pytest.MonkeyPatch, capsys) -> None:  # noqa: ANN001
    recorder = Recorder()
    monkeypatch.setattr(release.subprocess, "run", recorder)
    monkeypatch.setattr(release, "read_version", lambda: VERSION)
    monkeypatch.setattr(release, "preflight", lambda v: SOURCE)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "n")

    assert release.main(["publish"]) == 1

    assert recorder.targets() == GATE_TARGETS
    assert not any(call[:2] == ["gh", "release"] for call in recorder.calls)
    assert "not confirmed" in capsys.readouterr().err


def test_a_failing_preflight_runs_no_step(monkeypatch: pytest.MonkeyPatch, capsys) -> None:  # noqa: ANN001
    recorder = Recorder()
    monkeypatch.setattr(release.subprocess, "run", recorder)
    monkeypatch.setattr(release, "read_version", lambda: VERSION)

    def dirty(version):  # noqa: ANN001
        raise release.ReleaseError("the working tree has uncommitted changes")

    monkeypatch.setattr(release, "preflight", dirty)
    assert release.main(["publish", "--yes"]) == 1
    assert recorder.calls == []
    assert "uncommitted changes" in capsys.readouterr().err


def test_a_failing_gate_never_reaches_the_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = Recorder(fail_on="dist-check")
    monkeypatch.setattr(release.subprocess, "run", recorder)
    monkeypatch.setattr(release, "read_version", lambda: VERSION)
    monkeypatch.setattr(release, "preflight", lambda v: SOURCE)
    monkeypatch.setattr(release, "confirm", lambda v, yes: pytest.fail("prompted after a failure"))
    assert release.main(["publish"]) == 1
    assert recorder.targets() == GATE_TARGETS[: GATE_TARGETS.index("dist-check") + 1]


def test_an_unparseable_manifest_version_stops_before_anything_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys  # noqa: ANN001
) -> None:
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text('[project]\nversion = "0.2.0-rc1"\n')
    recorder = Recorder()
    monkeypatch.setattr(release.subprocess, "run", recorder)
    read_version = release.read_version
    monkeypatch.setattr(release, "read_version", lambda: read_version(manifest))

    assert release.main(["check"]) == 1
    assert recorder.calls == []
    assert "canonical PEP 440" in capsys.readouterr().err


# --- the npm package ----------------------------------------------------------


def _npm_package(tmp_path: Path, version: str, lock_version: str | None = None) -> tuple[Path, Path]:
    manifest = tmp_path / "package.json"
    lockfile = tmp_path / "package-lock.json"
    manifest.write_text(json.dumps({"name": "@terminal-research/aion", "version": version}))
    locked = lock_version or version
    lockfile.write_text(json.dumps({"version": locked, "packages": {"": {"version": locked}}}))
    return manifest, lockfile


def test_an_npm_package_at_the_npm_spelling_passes(tmp_path: Path) -> None:
    CHECK_NPM_PACKAGE(release.parse_version("0.3.0rc1"), *_npm_package(tmp_path, "0.3.0-rc.1"))


def test_an_npm_package_at_another_version_names_what_holds_it(tmp_path: Path) -> None:
    manifest, lockfile = _npm_package(tmp_path, "0.2.1", lock_version="0.1.2")

    with pytest.raises(release.ReleaseError) as refused:
        CHECK_NPM_PACKAGE(release.parse_version("0.2.1"), manifest, lockfile)

    assert "package-lock.json has 0.1.2" in str(refused.value)
    assert "package.json has" not in str(refused.value)
    assert "make release-prepare" in str(refused.value)


def test_a_final_release_needs_its_section_in_the_npm_changelog(tmp_path: Path) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## Unreleased\n\n* a change\n")

    with pytest.raises(release.ReleaseError, match=r"no section '## 0\.2\.1 \(YYYY-MM-DD\)'"):
        CHECK_NPM_CHANGELOG(release.parse_version("0.2.1"), changelog)

    changelog.write_text("# Changelog\n\n## 0.2.1 (2026-12-01)\n\nNo changes to the CLI.\n")
    CHECK_NPM_CHANGELOG(release.parse_version("0.2.1"), changelog)


def test_a_prerelease_may_stay_unreleased_in_the_npm_changelog(tmp_path: Path) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## Unreleased\n")

    CHECK_NPM_CHANGELOG(release.parse_version("0.3.0rc1"), changelog)


def test_npm_reports_a_published_version(monkeypatch: pytest.MonkeyPatch) -> None:
    body = json.dumps({"versions": {"0.1.2": {}, "0.3.0-rc.1": {}}}).encode()
    monkeypatch.setattr(release.urllib.request, "urlopen", lambda *a, **k: FakeResponse(body))

    assert release.npm_has_version(release.parse_version("0.3.0rc1")) is True
    assert release.npm_has_version(release.parse_version("0.2.1")) is False


def test_a_package_npm_does_not_know_is_not_published(monkeypatch: pytest.MonkeyPatch) -> None:
    def not_found(*args, **kwargs):  # noqa: ANN002, ANN003
        raise urllib.error.HTTPError("https://registry.npmjs.org", 404, "Not Found", None, None)

    monkeypatch.setattr(release.urllib.request, "urlopen", not_found)
    assert release.npm_has_version(VERSION) is False


def test_the_gate_checks_the_npm_package_before_any_step(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = Recorder()
    monkeypatch.setattr(release.subprocess, "run", recorder)

    def behind(version):  # noqa: ANN001
        raise release.ReleaseError("the npm package is not at 0.2.0")

    monkeypatch.setattr(release, "check_npm_package", behind)
    with pytest.raises(release.ReleaseError, match="npm package is not at"):
        release.run_gate(VERSION, python=None)
    assert recorder.calls == []


def test_prepare_gives_the_npm_package_the_version_and_rebuilds_the_bundle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[list[str], Path]] = []
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## Unreleased\n\n* a change\n")
    monkeypatch.setattr(release, "NPM_CHANGELOG", changelog)

    def run(argv, **kwargs):  # noqa: ANN001, ANN003
        calls.append((list(argv), kwargs["cwd"]))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(release.subprocess, "run", run)
    monkeypatch.setattr(release, "read_version", lambda: release.parse_version("0.3.0rc1"))

    assert release.main(["prepare"]) == 0

    assert calls[0] == (
        ["npm", "version", "0.3.0-rc.1", "--no-git-tag-version", "--allow-same-version"],
        release.NPM_DIR,
    )
    assert calls[1] == (["npm", "pkg", "set", "aion.changedIn=0.3.0-rc.1"], release.NPM_DIR)
    assert calls[2][0][-1] == "libs/aion-chat-ui/node_modules/.package-lock.json"
    assert calls[3] == (["npm", "run", "prepare:python"], release.NPM_DIR)


def test_npm_version_prints_the_npm_spelling(monkeypatch: pytest.MonkeyPatch, capsys) -> None:  # noqa: ANN001
    monkeypatch.setattr(release, "read_version", lambda: release.parse_version("0.3.0rc1"))

    assert release.main(["npm-version"]) == 0
    assert capsys.readouterr().out == "0.3.0-rc.1\n"



# --- the changelogs -----------------------------------------------------------

SDK_CHANGELOG = "# Changelog\n\n## Unreleased\n\n### Features\n\n* a feature\n\n## 0.2.0 (2026-11-20)\n\n* an older one\n"
NPM_CHANGELOG = "# Changelog\n\n## Unreleased\n\n### Features\n\n* a feature\n\n## 0.1.2 (2026-04-21)\n\nFirst release.\n"


def test_a_final_release_names_the_sdk_section_with_its_comparison() -> None:
    version = release.parse_version("0.2.1")

    named = release.name_sdk_section(SDK_CHANGELOG, version, "py-v0.2.0", "2026-12-01")

    assert named == SDK_CHANGELOG.replace(
        "## Unreleased",
        "## [0.2.1](https://github.com/Terminal-Research/aion-python-sdk/compare/py-v0.2.0...v0.2.1) (2026-12-01)",
    )
    # Named once: preparing the same release again changes nothing.
    assert release.name_sdk_section(named, version, "py-v0.2.0", "2026-12-02") == named


def test_a_first_release_has_no_comparison() -> None:
    named = release.name_sdk_section(SDK_CHANGELOG, release.parse_version("0.2.1"), None, "2026-12-01")
    assert "\n## 0.2.1 (2026-12-01)\n" in named


def test_the_cli_section_is_named_after_the_release() -> None:
    named = release.name_npm_section(NPM_CHANGELOG, release.parse_version("0.2.1"), "2026-12-01")
    assert named == NPM_CHANGELOG.replace("## Unreleased", "## 0.2.1 (2026-12-01)")


@pytest.mark.parametrize("after", ["## 0.2.1 (2026-12-01)\n\n* a feature\n", ""])
def test_an_empty_cli_section_says_the_cli_did_not_change(after: str) -> None:
    changelog = "# Changelog\n\n## Unreleased\n\n" + after

    named = release.name_npm_section(changelog, release.parse_version("0.2.2"), "2026-12-05")

    assert named == (
        "# Changelog\n\n## 0.2.2 (2026-12-05)\n\nNo changes to the CLI; released with "
        "[aionto-sdk 0.2.2](https://pypi.org/project/aionto-sdk/0.2.2/).\n" + ("\n" + after if after else "")
    )


def test_a_prerelease_leaves_both_changelogs_unreleased() -> None:
    version = release.parse_version("0.2.1rc1")
    assert release.name_sdk_section(SDK_CHANGELOG, version, "py-v0.2.0", "2026-12-01") == SDK_CHANGELOG
    assert release.name_npm_section(NPM_CHANGELOG, version, "2026-12-01") == NPM_CHANGELOG


def test_a_changelog_with_neither_unreleased_nor_the_section_is_refused() -> None:
    with pytest.raises(release.ReleaseError, match="neither '## Unreleased' nor a section for 0.2.1"):
        release.name_sdk_section("# Changelog\n\n## 0.2.0 (2026-11-20)\n", release.parse_version("0.2.1"), None, "2026-12-01")


def test_a_final_release_needs_its_section_in_the_sdk_changelog(tmp_path: Path) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(SDK_CHANGELOG)

    with pytest.raises(release.ReleaseError, match="no section for 0.2.1: run `make release-prepare`"):
        CHECK_CHANGELOG(release.parse_version("0.2.1"), changelog)
    CHECK_CHANGELOG(release.parse_version("0.2.1rc1"), changelog)

    changelog.write_text(release.name_sdk_section(SDK_CHANGELOG, release.parse_version("0.2.1"), "py-v0.2.0", "2026-12-01"))
    CHECK_CHANGELOG(release.parse_version("0.2.1"), changelog)


LS_REMOTE = "\n".join(
    f"{'0' * 40}\trefs/tags/{tag}"
    for tag in ["py-v0.1.0rc1", "py-v0.1.0", "v0.1.1", "v0.1.2", "py-v0.2.0", "v0.2.1rc1", "v0.3.0", "latest"]
)


@pytest.mark.parametrize(
    ("text", "previous"),
    [
        ("0.2.1", "py-v0.2.0"),  # the tags before the switch to v<version> count
        ("0.2.1rc2", "py-v0.2.0"),  # a pre-release is not a release to compare with
        ("0.3.1", "v0.3.0"),
        ("0.1.0", None),
    ],
)
def test_the_previous_release_is_the_newest_final_tag_before_the_version(
    monkeypatch: pytest.MonkeyPatch, text: str, previous: str | None
) -> None:
    monkeypatch.setattr(release, "capture", lambda argv: LS_REMOTE)
    assert release.previous_release_tag(release.parse_version(text)) == previous


def test_prepare_names_both_changelogs_for_a_final_release(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sdk, npm = tmp_path / "CHANGELOG.md", tmp_path / "npm-CHANGELOG.md"
    sdk.write_text(SDK_CHANGELOG)
    npm.write_text("# Changelog\n\n## Unreleased\n")
    monkeypatch.setattr(release, "CHANGELOG", sdk)
    monkeypatch.setattr(release, "NPM_CHANGELOG", npm)
    monkeypatch.setattr(release, "date", type("Today", (), {"today": staticmethod(lambda: date(2026, 12, 1))}))
    monkeypatch.setattr(release, "previous_release_tag", lambda version: "py-v0.2.0")
    monkeypatch.setattr(release, "read_version", lambda: release.parse_version("0.2.1"))
    steps: list[list[str]] = []
    monkeypatch.setattr(release, "run_step", lambda name, argv, cwd=None: steps.append(argv))

    assert release.main(["prepare"]) == 0

    # The CLI's section is empty: the release does not change the CLI.
    assert not any(step[:2] == ["npm", "pkg"] for step in steps)

    assert "## [0.2.1](https://github.com/Terminal-Research/aion-python-sdk/compare/py-v0.2.0...v0.2.1) (2026-12-01)" in sdk.read_text()
    assert npm.read_text().startswith("# Changelog\n\n## 0.2.1 (2026-12-01)\n\nNo changes to the CLI;")


def _named(version: str, sdk: str = SDK_CHANGELOG, npm: str = NPM_CHANGELOG) -> tuple[str, str]:
    parsed = release.parse_version(version)
    return (
        release.name_sdk_section(sdk, parsed, "py-v0.2.0", "2026-12-01"),
        release.name_npm_section(npm, parsed, "2026-12-01"),
    )


def test_a_final_release_s_notes_are_its_sections_of_both_changelogs() -> None:
    notes = release.release_notes(release.parse_version("0.2.1"), *_named("0.2.1"), "py-v0.2.0")

    assert notes == (
        "## aionto-sdk 0.2.1\n\n### Features\n\n* a feature\n\n"
        "## @terminal-research/aion 0.2.1\n\n### Features\n\n* a feature\n\n"
        "**Full Changelog**: https://github.com/Terminal-Research/aion-python-sdk/compare/py-v0.2.0...v0.2.1\n"
    )


def test_a_release_without_cli_changes_says_so_in_its_notes() -> None:
    notes = release.release_notes(
        release.parse_version("0.2.1"), *_named("0.2.1", npm="# Changelog\n\n## Unreleased\n"), None
    )

    assert notes.endswith("## @terminal-research/aion 0.2.1\n\nNo changes to the CLI.\n")
    assert "Full Changelog" not in notes


def test_a_prerelease_s_notes_are_the_unreleased_sections() -> None:
    notes = release.release_notes(
        release.parse_version("0.2.1rc1"), SDK_CHANGELOG, "# Changelog\n\n## 0.1.2 (2026-04-21)\n", "py-v0.2.0"
    )

    assert notes.startswith("## aionto-sdk 0.2.1rc1\n\n### Features\n\n* a feature\n\n")
    assert "## @terminal-research/aion 0.2.1-rc.1\n\nNo changes to the CLI.\n\n" in notes
    assert notes.endswith("/compare/py-v0.2.0...v0.2.1rc1\n")


def test_a_final_release_without_its_section_has_no_notes() -> None:
    with pytest.raises(release.ReleaseError, match="no section for 0.2.1"):
        release.release_notes(release.parse_version("0.2.1"), SDK_CHANGELOG, NPM_CHANGELOG, None)


def test_the_notes_are_read_before_the_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """A changelog the notes cannot be read from stops the release before anything is asked."""
    monkeypatch.setattr(release.subprocess, "run", Recorder())
    monkeypatch.setattr(release, "read_version", lambda: VERSION)
    monkeypatch.setattr(release, "preflight", lambda v: SOURCE)

    def unreadable(version):  # noqa: ANN001
        raise release.ReleaseError("CHANGELOG.md has no section for 0.2.0")

    monkeypatch.setattr(release, "read_release_notes", unreadable)
    monkeypatch.setattr(release, "confirm", lambda v, yes: pytest.fail("prompted without notes"))
    assert release.main(["publish"]) == 1


@pytest.mark.parametrize(
    ("text", "changelog", "changed"),
    [
        ("0.2.1", "## 0.2.1 (2026-12-01)\n\n### Features\n\n* a feature\n", True),
        ("0.2.1", "## 0.2.1 (2026-12-01)\n\nNo changes to the CLI; released with aionto-sdk 0.2.1.\n", False),
        ("0.2.1", "## Unreleased\n\n* a feature\n", False),  # not yet named after the release
        ("0.2.1rc1", "## Unreleased\n\n* a feature\n\n## 0.2.0 (2026-11-20)\n\n* older\n", True),
        ("0.2.1rc1", "## Unreleased\n\n## 0.2.0 (2026-11-20)\n\n* older\n", False),
    ],
)
def test_a_release_changes_the_cli_when_its_section_lists_a_change(text: str, changelog: str, changed: bool) -> None:
    assert release.changes_the_cli(release.parse_version(text), "# Changelog\n\n" + changelog) is changed
