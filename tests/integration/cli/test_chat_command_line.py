"""How ``aio`` and the ``aion`` commands that run it answer a command line by itself.

A request for help and a wrong command line are both settled before the CLI
reads a setting or opens a connection, so these tests need no agent. The
bundled CLI runs on real Node, directly and through the Python launcher, and
``fixtures/local_only_fetch.mjs`` fails any request that would leave the
machine.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
BUNDLE = ROOT / "src/aion/cli/bin/cli.mjs"
FIXTURES = Path(__file__).parent / "fixtures"
RUN_TIMEOUT_SECONDS = 60


@pytest.fixture(scope="module")
def node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("The chat CLI requires Node 22 or newer")
    return node


def _run(command: list[str], directory: Path) -> subprocess.CompletedProcess:
    """Run a command with this shell's basics only, an empty stdin and no way off the machine."""
    env = {name: os.environ[name] for name in ("PATH", "HOME", "LANG", "TMPDIR") if name in os.environ}
    env.update(
        PYTHON_DOTENV_DISABLED="1",
        XDG_CONFIG_HOME=str(directory / "config"),
        AION_CHAT_SKIP_UPDATE_CHECK="1",
        PYTHONPATH=str(ROOT / "src"),
        NODE_OPTIONS=f"--import={FIXTURES / 'local_only_fetch.mjs'}",
    )
    return subprocess.run(
        command,
        cwd=directory,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=RUN_TIMEOUT_SECONDS,
        check=False,
    )


def _aio(node: str, *arguments: str) -> list[str]:
    return [node, str(BUNDLE), *arguments]


def _aion(*arguments: str) -> list[str]:
    return [sys.executable, "-m", "aion.cli", *arguments]


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_aio_run_help_goes_to_stdout_and_exits_0(node, tmp_path, flag):
    result = _run(_aio(node, "run", flag), tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("Usage:\n  aio run [options] [message]")
    assert "Exit codes:" in result.stdout
    assert result.stderr == ""


@pytest.mark.parametrize(
    "arguments",
    [["-h"], ["help"], ["chat", "-h"], ["login", "-h"], ["login", "--help"], ["workspace", "-h"]],
    ids=" ".join,
)
def test_aio_shows_the_general_help_and_exits_0(node, tmp_path, arguments):
    result = _run(_aio(node, *arguments), tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("Usage:\n  aio chat [options]")
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("arguments", "first_line"),
    [
        (["skills", "-h"], "skills install <catalog-id-or-name> [options]"),
        (["skills", "install", "-h"], "skills install <catalog-id-or-name> [options]"),
        (["files", "-h"], "Usage: aio files upload PATH [options]"),
    ],
    ids=lambda value: " ".join(value) if isinstance(value, list) else "",
)
def test_aio_commands_with_their_own_parser_show_their_help(node, tmp_path, arguments, first_line):
    result = _run(_aio(node, *arguments), tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == first_line
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("arguments", "first_line"),
    [
        (["skills", "-h"], "skills install <catalog-id-or-name> [options]"),
        (["files", "-h"], "Usage: aion files upload PATH [options]"),
    ],
    ids=lambda value: " ".join(value) if isinstance(value, list) else "",
)
def test_aion_forwards_the_short_help_option_to_the_bundle(node, tmp_path, arguments, first_line):
    result = _run(_aion(*arguments), tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == first_line
    assert result.stderr == ""
