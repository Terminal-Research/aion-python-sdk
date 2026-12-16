"""Tests for the standalone chat launcher."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from aion.cli.services.chat import launcher

_read_node_version = launcher._node_version


@pytest.fixture(autouse=True)
def node_version(monkeypatch):
    """What ``node --version`` answers in a test, and how often it was asked.

    No test here starts a real ``node``: the version is the one a test sets,
    Node.js 22 unless it says otherwise.
    """
    state = {"version": "v22.3.0", "calls": 0}

    def read(_node_binary: str):
        state["calls"] += 1
        return state["version"]

    monkeypatch.setattr(launcher, "_node_version", read)
    return state


def test_chat_launch_options_to_args() -> None:
    """Ensure launcher arguments are serialized for the UI binary."""
    options = launcher.ChatLaunchOptions(
        endpoint="http://localhost:8000",
        agent_id="demo-agent",
        token="secret-token",
        headers={"X-Test": "one"},
        push_notifications=True,
        push_receiver="http://localhost:5050",
    )

    assert options.to_args() == [
        "chat",
        "--url",
        "http://localhost:8000",
        "--agent-id",
        "demo-agent",
        "--token",
        "secret-token",
        "--header",
        "X-Test=one",
        "--push-notifications",
        "--push-receiver",
        "http://localhost:5050",
    ]


def test_chat_launch_options_omits_endpoint_when_not_supplied() -> None:
    """Ensure environment-backed chat launches do not force a local URL."""
    options = launcher.ChatLaunchOptions(
        endpoint=None,
        agent_id=None,
        token=None,
        headers={},
        push_notifications=False,
        push_receiver="http://localhost:5000",
    )

    assert options.to_args() == ["chat"]


def test_chat_run_launch_options_to_args() -> None:
    """Ensure headless run arguments are serialized for the UI binary."""
    options = launcher.ChatRunLaunchOptions(
        endpoint="http://localhost:8000",
        agent_id="demo-agent",
        agent="@team-agent",
        token="secret-token",
        headers={"X-Test": "one"},
        push_notifications=True,
        push_receiver="http://localhost:5050",
        request_mode="streaming-message",
        response_mode="a2a",
        message="hello there",
    )

    assert options.to_args() == [
        "run",
        "--url",
        "http://localhost:8000",
        "--agent-id",
        "demo-agent",
        "--agent",
        "@team-agent",
        "--token",
        "secret-token",
        "--header",
        "X-Test=one",
        "--push-notifications",
        "--push-receiver",
        "http://localhost:5050",
        "--request-mode",
        "streaming-message",
        "--response-mode",
        "a2a",
        "--",
        "hello there",
    ]


def test_resolve_chat_command_prefers_packaged_binary(
    monkeypatch, tmp_path: Path
) -> None:
    """Ensure packaged binaries win when no source-checkout UI is available."""
    binary = tmp_path / "aion-chat-ui-darwin-arm64"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)

    monkeypatch.setattr(launcher, "_packaged_resource_root", lambda: tmp_path)
    monkeypatch.setattr(launcher, "_platform_binary_name", lambda: binary.name)
    monkeypatch.setattr(launcher.shutil, "which", lambda _name: "/usr/bin/node")
    monkeypatch.setattr(launcher, "_repo_root_from_checkout", lambda: None)

    assert launcher.resolve_chat_command() == [str(binary)]


def test_resolve_chat_command_falls_back_to_packaged_bundle(
    monkeypatch, tmp_path: Path
) -> None:
    """Ensure unsupported binary platforms still fall back to the bundled JS UI."""
    bundle = tmp_path / "cli.mjs"
    bundle.write_text("console.log('chat');\n")

    monkeypatch.setattr(launcher, "_packaged_resource_root", lambda: tmp_path)
    monkeypatch.setattr(
        launcher,
        "_platform_binary_name",
        lambda: (_ for _ in ()).throw(launcher.BinaryResolutionError("unsupported")),
    )
    monkeypatch.setattr(launcher.shutil, "which", lambda _name: "/usr/bin/node")
    monkeypatch.setattr(launcher, "_repo_root_from_checkout", lambda: None)

    assert launcher.resolve_chat_command() == ["/usr/bin/node", str(bundle)]


def test_resolve_chat_command_prefers_checkout_bundle_over_packaged_artifacts(
    monkeypatch, tmp_path: Path
) -> None:
    """Ensure source-checkout bundles win during local editable development."""
    repo_root = tmp_path / "repo"
    checkout_bundle = repo_root / "libs" / "aion-chat-ui" / "dist" / "cli.mjs"
    checkout_bundle.parent.mkdir(parents=True)
    checkout_bundle.write_text("console.log('checkout');\n")
    packaged_bundle = tmp_path / "cli.mjs"
    packaged_bundle.write_text("console.log('packaged');\n")
    binary = tmp_path / "aion-chat-ui-darwin-arm64"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)

    monkeypatch.setattr(launcher, "_packaged_resource_root", lambda: tmp_path)
    monkeypatch.setattr(launcher, "_platform_binary_name", lambda: binary.name)
    monkeypatch.setattr(launcher.shutil, "which", lambda _name: "/usr/bin/node")
    monkeypatch.setattr(launcher, "_repo_root_from_checkout", lambda: repo_root)

    assert launcher.resolve_chat_command() == [
        "/usr/bin/node",
        str(checkout_bundle),
    ]


def _packaged_bundle_only(monkeypatch, tmp_path: Path, node: str | None) -> Path:
    """An installed wheel: the packaged bundle, no binary, no checkout."""
    bundle = tmp_path / "cli.mjs"
    bundle.write_text("console.log('chat');\n")
    monkeypatch.setattr(launcher, "_packaged_resource_root", lambda: tmp_path)
    monkeypatch.setattr(launcher, "_platform_binary_name", lambda: "aion-chat-ui-darwin-arm64")
    monkeypatch.setattr(launcher.shutil, "which", lambda _name: node)
    monkeypatch.setattr(launcher, "_repo_root_from_checkout", lambda: None)
    return bundle


def test_resolve_chat_command_names_a_missing_node(monkeypatch, tmp_path: Path, node_version) -> None:
    """Without ``node`` on PATH the error says so, in one line, for the command that ran."""
    _packaged_bundle_only(monkeypatch, tmp_path, node=None)

    with pytest.raises(launcher.BinaryResolutionError) as error:
        launcher.resolve_chat_command("aion skills")

    assert str(error.value) == "aion skills needs Node.js 22 or newer on PATH; none was found."
    assert node_version["calls"] == 0


@pytest.mark.parametrize("version", ["v16.14.0", "v20.17.0", "v21.7.3"])
def test_resolve_chat_command_names_a_node_that_is_too_old(
    monkeypatch, tmp_path: Path, node_version, version
) -> None:
    """A ``node`` below 22 does not start the bundle; the error carries its version."""
    _packaged_bundle_only(monkeypatch, tmp_path, node="/usr/bin/node")
    node_version["version"] = version

    with pytest.raises(launcher.BinaryResolutionError) as error:
        launcher.resolve_chat_command("aion files")

    assert str(error.value) == f"aion files needs Node.js 22 or newer; node on PATH is {version}."
    assert node_version["calls"] == 1


@pytest.mark.parametrize("version", ["v22.0.0", "v22.3.0", "v26.12.1"])
def test_resolve_chat_command_runs_the_bundle_on_node_22_or_newer(
    monkeypatch, tmp_path: Path, node_version, version
) -> None:
    bundle = _packaged_bundle_only(monkeypatch, tmp_path, node="/usr/bin/node")
    node_version["version"] = version

    assert launcher.resolve_chat_command() == ["/usr/bin/node", str(bundle)]
    assert node_version["calls"] == 1


def test_resolve_chat_command_runs_the_bundle_when_the_version_cannot_be_read(
    monkeypatch, tmp_path: Path, node_version
) -> None:
    """Only a version known to be too old stops the launch."""
    bundle = _packaged_bundle_only(monkeypatch, tmp_path, node="/usr/bin/node")
    node_version["version"] = None

    assert launcher.resolve_chat_command() == ["/usr/bin/node", str(bundle)]


def test_resolve_chat_command_asks_for_a_build_when_no_bundle_exists(
    monkeypatch, tmp_path: Path
) -> None:
    """A checkout whose bundle was never built gets the command that builds it."""
    repo_root = tmp_path / "repo"
    (repo_root / "libs" / "aion-chat-ui").mkdir(parents=True)
    packaged = tmp_path / "packaged"
    packaged.mkdir()
    monkeypatch.setattr(launcher, "_packaged_resource_root", lambda: packaged)
    monkeypatch.setattr(launcher, "_platform_binary_name", lambda: "aion-chat-ui-darwin-arm64")
    monkeypatch.setattr(launcher.shutil, "which", lambda _name: "/usr/bin/node")
    monkeypatch.setattr(launcher, "_repo_root_from_checkout", lambda: repo_root)

    with pytest.raises(launcher.BinaryResolutionError) as error:
        launcher.resolve_chat_command("aion chat")

    assert str(error.value) == (
        "aion chat has no built chat bundle to run. "
        "Build and stage it from libs/aion-chat-ui with:\n\n  npm run prepare:python"
    )


@pytest.mark.parametrize("node, version", [(None, None), ("/usr/bin/node", "v16.14.0")])
def test_resolve_chat_command_runs_a_packaged_binary_without_a_usable_node(
    monkeypatch, tmp_path: Path, node_version, node, version
) -> None:
    """The packaged binary carries its own runtime, whatever ``node`` is on PATH."""
    repo_root = tmp_path / "repo"
    checkout_bundle = repo_root / "libs" / "aion-chat-ui" / "dist" / "cli.mjs"
    checkout_bundle.parent.mkdir(parents=True)
    checkout_bundle.write_text("console.log('checkout');\n")
    binary = tmp_path / "aion-chat-ui-darwin-arm64"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setattr(launcher, "_packaged_resource_root", lambda: tmp_path)
    monkeypatch.setattr(launcher, "_platform_binary_name", lambda: binary.name)
    monkeypatch.setattr(launcher.shutil, "which", lambda _name: node)
    monkeypatch.setattr(launcher, "_repo_root_from_checkout", lambda: repo_root)
    node_version["version"] = version

    assert launcher.resolve_chat_command() == [str(binary)]


def test_node_version_reads_what_node_prints(monkeypatch) -> None:
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(stdout="v20.17.0\n", returncode=0)

    monkeypatch.setattr(launcher.subprocess, "run", run)

    assert _read_node_version("/usr/bin/node") == "v20.17.0"
    assert calls[0][0] == ["/usr/bin/node", "--version"]
    assert launcher._node_major("v20.17.0") == 20
    assert launcher._node_major("not a version") is None


def test_node_version_is_unknown_when_node_cannot_be_run(monkeypatch) -> None:

    def run(_command, **_kwargs):
        raise OSError("exec format error")

    monkeypatch.setattr(launcher.subprocess, "run", run)

    assert _read_node_version("/usr/bin/node") is None


@pytest.mark.parametrize(
    "arguments, command",
    [
        (["chat"], "aion chat"),
        (["run", "--", "hello"], "aion chat run"),
        (["login"], "aion chat login"),
        (["env", "staging"], "aion chat login"),
        (["workspace"], "aion workspace"),
        (["skills", "install", "x"], "aion skills"),
        (["files", "upload", "x"], "aion files"),
    ],
)
def test_launch_names_the_aion_command_to_the_resolver(monkeypatch, arguments, command) -> None:
    """A resolution error names the command the user ran, not the bundle's."""
    named = []

    def resolve(aion_command):
        named.append(aion_command)
        return ["node", "/tmp/cli.mjs"]

    monkeypatch.setattr(launcher, "resolve_chat_command", resolve)

    launcher.launch_chat_command(arguments, runner=lambda *_a, **_k: SimpleNamespace(returncode=0))

    assert named == [command]


def test_launch_chat_returns_process_exit_code(monkeypatch) -> None:
    """Ensure the launcher returns the child process exit status."""
    options = launcher.ChatLaunchOptions(
        endpoint=None,
        agent_id=None,
        token=None,
        headers={},
        push_notifications=False,
        push_receiver="http://localhost:5000",
    )
    recorded: dict[str, object] = {}

    def fake_runner(command, check, env):
        recorded["command"] = command
        recorded["check"] = check
        recorded["env"] = env
        return SimpleNamespace(returncode=7)

    monkeypatch.setattr(launcher, "resolve_chat_command", lambda _command: ["node", "/tmp/cli.mjs"])

    exit_code = launcher.launch_chat(options, runner=fake_runner)

    assert exit_code == 7
    assert recorded["command"] == [
        "node",
        "/tmp/cli.mjs",
        "chat",
    ]
    assert recorded["check"] is False
    assert isinstance(recorded["env"], dict)
    assert recorded["env"]["AION_CHAT_SKIP_UPDATE_CHECK"] == "1"
    helper = json.loads(recorded["env"]["AION_CHAT_CREDENTIAL_HELPER"])
    assert helper[:2] == [launcher.sys.executable, "-m"]
    assert helper[2] == "aion.cli.services.chat.credentials"


def test_launch_chat_run_returns_process_exit_code(monkeypatch) -> None:
    """Ensure headless launches include the run subcommand and return child status."""
    options = launcher.ChatRunLaunchOptions(
        endpoint=None,
        agent_id=None,
        agent="@team-agent",
        token=None,
        headers={},
        push_notifications=False,
        push_receiver="http://localhost:5000",
        request_mode="send-message",
        response_mode="message",
        message="hello",
    )
    recorded: dict[str, object] = {}

    def fake_runner(command, check, env):
        recorded["command"] = command
        recorded["check"] = check
        recorded["env"] = env
        return SimpleNamespace(returncode=5)

    monkeypatch.setattr(launcher, "resolve_chat_command", lambda _command: ["node", "/tmp/cli.mjs"])

    exit_code = launcher.launch_chat_run(options, runner=fake_runner)

    assert exit_code == 5
    assert recorded["command"] == [
        "node",
        "/tmp/cli.mjs",
        "run",
        "--agent",
        "@team-agent",
        "--request-mode",
        "send-message",
        "--response-mode",
        "message",
        "--",
        "hello",
    ]
    assert recorded["check"] is False
    assert isinstance(recorded["env"], dict)
    assert recorded["env"]["AION_CHAT_SKIP_UPDATE_CHECK"] == "1"
    helper = json.loads(recorded["env"]["AION_CHAT_CREDENTIAL_HELPER"])
    assert helper[:2] == [launcher.sys.executable, "-m"]
    assert helper[2] == "aion.cli.services.chat.credentials"


def test_headless_stdin_marker_is_not_escaped():
    """The message separator must not turn the stdin marker into literal text."""
    options = launcher.ChatRunLaunchOptions(
        endpoint=None, agent_id=None, agent=None, token=None, headers={},
        push_notifications=False, push_receiver="http://localhost:5000",
        request_mode="send-message", response_mode="message", message="-",
        environment_id="development",
    )
    assert options.to_args()[-1] == "-"
    assert "--" not in options.to_args()
