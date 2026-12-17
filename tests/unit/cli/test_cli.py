"""Tests for the ``aion`` CLI entrypoint."""

from __future__ import annotations

import asyncio
import importlib
from importlib import metadata
from threading import Event, Thread

import pytest
from asyncclick.testing import CliRunner

from aion.cli.cli import __version__, cli
from aion.core.exceptions import ConfigurationError
from aion.cli.services.chat import BinaryResolutionError


async def test_version() -> None:
    """Verify that the version flag renders the package version."""
    runner = CliRunner()

    result = await runner.invoke(cli, ["--version"])

    assert result.exit_code == 0
    assert __version__ in result.output


def test_version_comes_from_the_installed_distribution() -> None:
    """One version, recorded in the manifest and read back from the install."""
    assert __version__ == metadata.version("aionto-sdk")


def test_version_falls_back_outside_an_installation(monkeypatch) -> None:
    """A checkout that was never installed still has a runnable CLI."""

    def not_installed(_name: str) -> str:
        raise metadata.PackageNotFoundError("aionto-sdk")

    monkeypatch.setattr(metadata, "version", not_installed)
    cli_module = importlib.reload(importlib.import_module("aion.cli.cli"))
    try:
        assert cli_module.__version__ == "0.0.0+dev"
    finally:
        monkeypatch.undo()
        importlib.reload(cli_module)


async def test_help_lists_chat_command() -> None:
    """Ensure the help output advertises the experimental chat command."""
    runner = CliRunner()

    result = await runner.invoke(cli, ["--help"])

    assert result.exit_code == 0
    assert "chat" in result.output
    assert "logs" in result.output
    assert "workspace" in result.output
    assert "files" in result.output


@pytest.mark.parametrize(
    "command",
    [
        [],
        ["serve"],
        ["validate"],
        ["logs"],
        ["db"],
        ["db", "migrate"],
        ["db", "check"],
        ["chat"],
        ["chat", "run"],
        ["chat", "login"],
        ["workspace"],
    ],
    ids=lambda command: " ".join(["aion", *command]),
)
async def test_short_help_option_shows_the_commands_help(command) -> None:
    """``-h`` is ``--help`` in the root command and in every command Click parses."""
    short = await CliRunner().invoke(cli, [*command, "-h"])
    long = await CliRunner().invoke(cli, [*command, "--help"])

    assert short.exit_code == 0, short.output
    assert short.output.startswith("Usage: ")
    assert short.output == long.output


@pytest.mark.parametrize("command", ["skills", "files"])
async def test_forwarding_commands_pass_the_short_help_option_on(monkeypatch, command) -> None:
    """``aion skills`` and ``aion files`` leave ``-h`` to the client they forward to."""
    module = importlib.import_module(f"aion.cli.commands.{command}")
    calls = []
    monkeypatch.setattr(module, "launch_chat_command", lambda arguments: calls.append(arguments) or 0)

    result = await CliRunner().invoke(cli, [command, "-h"])

    assert result.exit_code == 0
    assert calls == [[command, "-h"]]


@pytest.mark.parametrize("command", [["skills", "install", "x"], ["files", "upload", "x"], ["workspace"]])
async def test_commands_of_the_bundled_client_report_a_missing_node_in_one_line(monkeypatch, command) -> None:
    """A machine that cannot run the bundle gets the reason as the error line, not a traceback."""
    module = importlib.import_module(f"aion.cli.commands.{command[0]}")

    def launch(_arguments):
        raise BinaryResolutionError(f"aion {command[0]} needs Node.js 22 or newer on PATH; none was found.")

    monkeypatch.setattr(module, "launch_chat_command", launch)

    result = await CliRunner().invoke(cli, command)

    assert result.exit_code == 1
    assert result.output == f"Error: aion {command[0]} needs Node.js 22 or newer on PATH; none was found.\n"
    assert result.exception is None or isinstance(result.exception, SystemExit)


@pytest.mark.parametrize(
    "selector", [[], ["Terminal Research"], ["019ea602-925f-7d7d-b319-2f257e59b0fb"]]
)
async def test_workspace_forwards_selector_and_exit_status(monkeypatch, selector) -> None:
    """Forward the name or UUID intact and report a failed switch to the shell."""
    workspace_module = importlib.import_module("aion.cli.commands.workspace")
    calls = []

    def launch(arguments):
        calls.append(arguments)
        return 7

    monkeypatch.setattr(workspace_module, "launch_chat_command", launch)
    result = await CliRunner().invoke(cli, ["workspace", *selector])
    assert calls == [["workspace", *selector]]
    assert result.exit_code == 7


@pytest.mark.parametrize("exit_code", [0, 3])
async def test_chat_login_runs_the_bundle_login_and_reports_its_exit_status(monkeypatch, exit_code) -> None:
    """Sign in through the bundle's login command and pass its exit status to the shell."""
    chat_module = importlib.import_module("aion.cli.commands.chat")
    calls = []

    def launch(arguments):
        calls.append(arguments)
        return exit_code

    monkeypatch.setattr(chat_module, "launch_chat_command", launch)
    result = await CliRunner().invoke(cli, ["chat", "login"])
    assert calls == [["login"]]
    assert result.exit_code == exit_code


@pytest.mark.parametrize(
    "args",
    [
        ["chat", "login", "--env", "staging"],
        ["chat", "--env", "staging", "login"],
        ["chat", "login", "--env=staging"],
    ],
)
async def test_chat_login_saves_the_environment_before_signing_in(monkeypatch, args) -> None:
    chat_module = importlib.import_module("aion.cli.commands.chat")
    calls = []
    monkeypatch.setattr(chat_module, "launch_chat_command", lambda arguments: calls.append(arguments) or 0)
    result = await CliRunner().invoke(cli, args)
    assert calls == [["env", "staging"], ["login"]]
    assert result.exit_code == 0


async def test_chat_login_passes_a_development_origin(monkeypatch) -> None:
    chat_module = importlib.import_module("aion.cli.commands.chat")
    calls = []
    monkeypatch.setattr(chat_module, "launch_chat_command", lambda arguments: calls.append(arguments) or 0)
    result = await CliRunner().invoke(
        cli, ["chat", "login", "--env", "development", "http://localhost:8081"]
    )
    assert calls == [["env", "development", "http://localhost:8081"], ["login"]]
    assert result.exit_code == 0


async def test_chat_login_does_not_sign_in_when_the_environment_is_not_saved(monkeypatch) -> None:
    chat_module = importlib.import_module("aion.cli.commands.chat")
    calls = []
    monkeypatch.setattr(chat_module, "launch_chat_command", lambda arguments: calls.append(arguments) or 4)
    result = await CliRunner().invoke(cli, ["chat", "login", "--env", "staging"])
    assert calls == [["env", "staging"]]
    assert result.exit_code == 4


async def test_chat_login_takes_no_arguments(monkeypatch) -> None:
    chat_module = importlib.import_module("aion.cli.commands.chat")
    monkeypatch.setattr(chat_module, "launch_chat_command", lambda arguments: pytest.fail("launched"))
    result = await CliRunner().invoke(cli, ["chat", "login", "extra"])
    assert result.exit_code == 2


async def test_login_is_not_a_top_level_command() -> None:
    """The account login belongs to the chat; deployment commands use client credentials."""
    result = await CliRunner().invoke(cli, ["login"])
    assert result.exit_code != 0
    assert "No such command" in result.output


async def test_files_forwards_paths_options_and_exit_status(monkeypatch) -> None:
    calls = []

    def launch(arguments):
        calls.append(arguments)
        return 9

    files_module = importlib.import_module("aion.cli.commands.files")
    monkeypatch.setattr(files_module, "launch_chat_command", launch)
    args = ["files", "upload", "--tag", "sales", "--tag", "Draft Notes", "--", "-stats.csv"]
    result = await CliRunner().invoke(cli, args)
    assert calls == [args]
    assert result.exit_code == 9


async def test_chat_launches_ui(monkeypatch) -> None:
    """Ensure ``aion chat`` forwards CLI flags into launch options."""
    runner = CliRunner()
    chat_module = importlib.import_module("aion.cli.commands.chat")
    called: dict[str, object] = {}

    def fake_launch(options):
        called["options"] = options
        return 0

    monkeypatch.setattr(chat_module, "launch_chat", fake_launch)

    result = await runner.invoke(
        cli,
        [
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
        ],
    )

    assert result.exit_code == 0
    options = called["options"]
    assert options.endpoint == "http://localhost:8000"
    assert options.agent_id == "demo-agent"
    assert options.token == "secret-token"
    assert options.headers == {"X-Test": "one"}
    assert options.push_notifications is True
    assert options.push_receiver == "http://localhost:5050"


async def test_chat_reports_missing_artifact(monkeypatch) -> None:
    """Ensure binary resolution failures surface as Click exceptions."""
    runner = CliRunner()
    chat_module = importlib.import_module("aion.cli.commands.chat")

    def fake_launch(_options):
        raise BinaryResolutionError("missing chat artifact")

    monkeypatch.setattr(chat_module, "launch_chat", fake_launch)

    result = await runner.invoke(cli, ["chat", "--url", "http://localhost:8000"])

    assert result.exit_code != 0
    assert "missing chat artifact" in result.output


async def test_chat_defaults_to_local_proxy(monkeypatch) -> None:
    """Ensure ``aion chat`` lets the UI resolve the selected environment."""
    runner = CliRunner()
    chat_module = importlib.import_module("aion.cli.commands.chat")
    called: dict[str, object] = {}

    def fake_launch(options):
        called["options"] = options
        return 0

    monkeypatch.setattr(chat_module, "launch_chat", fake_launch)

    result = await runner.invoke(cli, ["chat"])

    assert result.exit_code == 0
    options = called["options"]
    assert options.endpoint is None


async def test_chat_run_launches_headless_ui(monkeypatch) -> None:
    """Ensure ``aion chat run`` forwards one-shot request options."""
    runner = CliRunner()
    chat_module = importlib.import_module("aion.cli.commands.chat")
    called: dict[str, object] = {}

    def fake_launch(options):
        called["options"] = options
        return 0

    monkeypatch.setattr(chat_module, "launch_chat_run", fake_launch)

    result = await runner.invoke(
        cli,
        [
            "chat",
            "run",
            "--new-session",
            "--url",
            "http://localhost:8000",
            "--agent",
            "@team-agent",
            "--request-mode",
            "streaming-message",
            "--response-mode",
            "a2a",
            "hello",
            "there",
        ],
    )

    assert result.exit_code == 0
    options = called["options"]
    assert options.new_session is True
    assert "--new-session" in options.to_args()
    assert options.agent == "@team-agent"
    assert options.request_mode == "streaming-message"
    assert options.response_mode == "a2a"
    assert options.message == "hello there"


async def test_chat_run_forwards_files_in_order(monkeypatch) -> None:
    """Ensure each ``--file`` of ``aion chat run`` reaches the chat UI, in order."""
    runner = CliRunner()
    chat_module = importlib.import_module("aion.cli.commands.chat")
    called: dict[str, object] = {}

    def fake_launch(options):
        called["options"] = options
        return 0

    monkeypatch.setattr(chat_module, "launch_chat_run", fake_launch)

    result = await runner.invoke(
        cli, ["chat", "run", "--file", "./app.py", "--file", "notes.md", "Why does it fail?"]
    )

    assert result.exit_code == 0
    options = called["options"]
    assert options.files == ("./app.py", "notes.md")
    args = options.to_args()
    assert args[args.index("--file"):] == [
        "--file", "./app.py", "--file", "notes.md", "--", "Why does it fail?"
    ]


async def test_chat_run_help_describes_headless_usage() -> None:
    """Ensure ``aion chat run --help`` includes headless usage guidance."""
    runner = CliRunner()

    result = await runner.invoke(cli, ["chat", "run", "--help"])

    assert result.exit_code == 0
    assert "Agent selection:" in result.output
    assert "a2a mode writes the A2A SendMessageResponse JSON" in result.output
    assert "aion chat run --agent @team-agent" in result.output
    assert "Write #<path> to attach that file" in result.output


@pytest.fixture
def credentials(monkeypatch):
    """The deployment credentials ``aion logs`` requires before it subscribes."""
    from aion.core.settings import api_settings

    monkeypatch.setattr(api_settings, "client_id", "test-client", raising=False)
    monkeypatch.setattr(api_settings, "client_secret", "test-secret", raising=False)


def _runner_with_separate_streams() -> CliRunner:
    """A runner whose result keeps stdout and stderr apart, on any supported Click."""
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:
        # Click 8.2 and later always separate the two streams.
        return CliRunner()


@pytest.mark.parametrize(
    "client_id, client_secret", [(None, None), ("test-client", None), (None, "test-secret")]
)
async def test_logs_without_credentials_is_one_error_line(monkeypatch, client_id, client_secret) -> None:
    """Missing credentials end ``aion logs`` before any request, with what to set."""
    from aion.core.settings import api_settings

    logs_service = importlib.import_module("aion.cli.services.logs")
    monkeypatch.setattr(api_settings, "client_id", client_id, raising=False)
    monkeypatch.setattr(api_settings, "client_secret", client_secret, raising=False)
    monkeypatch.setattr(
        logs_service, "AionGqlContextClient", lambda: pytest.fail("the platform was asked")
    )

    result = await CliRunner().invoke(cli, ["logs"])

    assert result.exit_code == 1
    assert result.output == (
        "Error: aion logs needs AION_CLIENT_ID and AION_CLIENT_SECRET, "
        "the credentials of the deployment whose logs it reads.\n"
    )
    assert isinstance(result.exception, SystemExit)


async def test_logs_says_on_stderr_since_when_it_waits(monkeypatch, credentials) -> None:
    """The waiting line goes to stderr; stdout carries log lines only."""
    logs_service = importlib.import_module("aion.cli.services.logs")
    order: list[str] = []

    class FakeClient:
        async def version_logs(self, *, start_time: str):
            order.append("subscribed")
            yield {
                "versionLogs": {
                    "timestamp": "2026-05-14T15:00:01Z",
                    "level": "INFO",
                    "message": "version ready",
                    "properties": [],
                }
            }

    class FakeContextClient:
        async def __aenter__(self):
            return FakeClient()

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return None

    logs_command = importlib.import_module("aion.cli.commands.logs")
    echo = logs_command.click.echo

    def recording_echo(message=None, **kwargs):
        order.append("waiting line" if kwargs.get("err") else "other")
        return echo(message, **kwargs)

    monkeypatch.setattr(logs_service, "AionGqlContextClient", FakeContextClient)
    monkeypatch.setattr(logs_command.click, "echo", recording_echo)

    result = await _runner_with_separate_streams().invoke(
        cli, ["logs", "--since", "2026-05-14T15:00:00Z"]
    )

    assert result.exit_code == 0
    assert result.stderr == "Waiting for logs since 2026-05-14T15:00:00Z. Press Ctrl+C to stop.\n"
    assert result.stdout == "[2026-05-14T15:00:01Z] INFO version ready\n"
    assert order == ["waiting line", "subscribed"]


async def test_logs_waits_from_now_when_since_is_not_given(monkeypatch, credentials) -> None:
    logs_service = importlib.import_module("aion.cli.services.logs")
    logs_command = importlib.import_module("aion.cli.commands.logs")

    class FakeClient:
        async def version_logs(self, *, start_time: str):
            return
            yield

    class FakeContextClient:
        async def __aenter__(self):
            return FakeClient()

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return None

    monkeypatch.setattr(logs_service, "AionGqlContextClient", FakeContextClient)
    monkeypatch.setattr(logs_command, "parse_since", lambda _since: "2026-12-16T10:15:00Z")

    result = await _runner_with_separate_streams().invoke(cli, ["logs"])

    assert result.exit_code == 0
    assert result.stderr == "Waiting for logs since 2026-12-16T10:15:00Z. Press Ctrl+C to stop.\n"
    assert result.stdout == ""


async def test_logs_tails_authenticated_version_logs(monkeypatch, credentials) -> None:
    """Ensure ``aion logs`` streams formatted version log events."""
    runner = CliRunner()
    logs_service = importlib.import_module("aion.cli.services.logs")
    called: dict[str, object] = {}

    class FakeClient:
        """Minimal client exposing the version log subscription."""

        async def version_logs(self, *, start_time: str):
            called["start_time"] = start_time
            yield {
                "versionLogs": {
                    "timestamp": "2026-05-14T15:00:01Z",
                    "level": "INFO",
                    "level_value": 20,
                    "message": "version ready",
                    "properties": [{"key": "requestId", "value": "req-1"}],
                }
            }

    class FakeContextClient:
        """Async context manager used instead of the real GraphQL client."""

        def __init__(self) -> None:
            called["initialized"] = True

        async def __aenter__(self):
            return FakeClient()

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            called["closed"] = True

    monkeypatch.setattr(logs_service, "AionGqlContextClient", FakeContextClient)

    result = await runner.invoke(
        cli, ["logs", "--since", "2026-05-14T15:00:00Z"]
    )

    assert result.exit_code == 0
    assert called == {
        "initialized": True,
        "start_time": "2026-05-14T15:00:00Z",
        "closed": True,
    }
    assert "[2026-05-14T15:00:01Z] INFO version ready" in result.output
    assert "requestId=req-1" not in result.output


async def test_logs_can_include_properties(monkeypatch, credentials) -> None:
    """Ensure structured properties are opt-in for log output."""
    runner = CliRunner()
    logs_service = importlib.import_module("aion.cli.services.logs")

    class FakeClient:
        """Minimal client exposing the version log subscription."""

        async def version_logs(self, *, start_time: str):
            yield {
                "versionLogs": {
                    "timestamp": "2026-05-14T15:00:01Z",
                    "level": "ERROR",
                    "level_value": 40,
                    "message": "failed",
                    "properties": [{"key": "taskId", "value": "task-1"}],
                }
            }

    class FakeContextClient:
        """Async context manager used instead of the real GraphQL client."""

        async def __aenter__(self):
            return FakeClient()

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return None

    monkeypatch.setattr(logs_service, "AionGqlContextClient", FakeContextClient)

    result = await runner.invoke(
        cli,
        [
            "logs",
            "--since",
            "2026-05-14T15:00:00Z",
            "--properties",
        ],
    )

    assert result.exit_code == 0
    assert "[2026-05-14T15:00:01Z] ERROR failed taskId=task-1" in result.output


def test_logs_worker_cancellation_stops_subscription_task() -> None:
    """Ensure worker-thread cancellation stops the websocket task."""
    logs_command = importlib.import_module("aion.cli.commands.logs")
    started = Event()
    cancelled = Event()
    loop_ready = Event()
    state: dict[str, object] = {}
    errors: list[BaseException] = []

    async def blocking_subscription() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    thread = Thread(
        target=logs_command._run_coro_in_worker,
        args=(blocking_subscription(), loop_ready, state, errors),
        daemon=True,
    )
    thread.start()

    assert started.wait(timeout=1)
    logs_command._cancel_worker(loop_ready, state, thread, timeout=2)
    assert cancelled.wait(timeout=2)
    assert not thread.is_alive()
    assert errors == []


async def test_environment_is_not_a_python_cli_command() -> None:
    """Ensure chat UI environment switching remains scoped to npm and composer."""
    runner = CliRunner()

    result = await runner.invoke(cli, ["env", "development"])

    assert result.exit_code != 0
    assert "No such command" in result.output


async def test_a_configuration_error_ends_the_command_with_its_message(monkeypatch) -> None:
    """A bad setting surfaces wherever a command first reads it; it is the error line, not a traceback."""
    db_command = importlib.import_module("aion.cli.commands.db")

    def bad_setting(_command, _name):
        raise ConfigurationError("AION_STALE_TASK_TIMEOUT is invalid: Input should be a valid number")

    monkeypatch.setattr(db_command, "_server_module", bad_setting)

    result = await CliRunner().invoke(cli, ["db", "check"])

    assert result.exit_code == 1
    assert result.output == "Error: AION_STALE_TASK_TIMEOUT is invalid: Input should be a valid number\n"
