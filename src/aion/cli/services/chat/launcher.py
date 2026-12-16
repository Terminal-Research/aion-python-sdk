"""Launch the standalone chat UI."""

from __future__ import annotations

from dataclasses import dataclass
import importlib.resources
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from typing import Callable, Optional

from aion.core.exceptions import AionError
from aion.core.utils.hints import format_hint


# RuntimeError stays a base: this was one before the SDK grew a common
# root, and code outside this repository may still catch it as one.
class BinaryResolutionError(AionError, RuntimeError):
    """Raised when nothing on this machine can run the standalone chat UI."""


AION_CHAT_SKIP_UPDATE_CHECK_ENV = "AION_CHAT_SKIP_UPDATE_CHECK"
AION_CHAT_CREDENTIAL_HELPER_ENV = "AION_CHAT_CREDENTIAL_HELPER"

# The bundle's supported range, as `engines.node` of libs/aion-chat-ui/package.json.
MIN_NODE_MAJOR = 22
NODE_VERSION_TIMEOUT_SECONDS = 10

# The `aion` command behind each first argument the launcher passes to the
# bundle, for messages that name the command the user ran.
_AION_COMMANDS = {
    "chat": "aion chat",
    "run": "aion chat run",
    "login": "aion chat login",
    "env": "aion chat login",
    "workspace": "aion workspace",
    "skills": "aion skills",
    "files": "aion files",
}


@dataclass(frozen=True)
class ChatLaunchOptions:
    """Arguments forwarded from ``aion chat`` to the standalone UI.

    Args:
        endpoint: Optional direct or proxied A2A endpoint URL.
        agent_id: Optional agent identifier for proxy-aware routing.
        token: Optional bearer token.
        headers: Additional HTTP headers.
        push_notifications: Whether to start the push notification receiver.
        push_receiver: Push notification receiver URL.
        environment_id: Optional Aion Chat account and registry environment.
        control_plane_origin: Optional explicit development API origin.
    """

    endpoint: Optional[str]
    agent_id: Optional[str]
    token: Optional[str]
    headers: dict[str, str]
    push_notifications: bool
    push_receiver: str
    environment_id: Optional[str] = None
    control_plane_origin: Optional[str] = None

    def to_args(self) -> list[str]:
        """Build the standalone chat command and its options."""
        args: list[str] = ["chat"]

        if self.environment_id:
            args.extend(["--env", self.environment_id])
            if self.control_plane_origin:
                args.append(self.control_plane_origin)
        if self.endpoint:
            args.extend(["--url", self.endpoint])
        if self.agent_id:
            args.extend(["--agent-id", self.agent_id])
        if self.token:
            args.extend(["--token", self.token])
        for key, value in self.headers.items():
            args.extend(["--header", f"{key}={value}"])
        if self.push_notifications:
            args.append("--push-notifications")
            args.extend(["--push-receiver", self.push_receiver])

        return args


@dataclass(frozen=True)
class ChatRunLaunchOptions:
    """Arguments forwarded from ``aion chat run`` to the standalone UI.

    Args:
        endpoint: Optional direct or proxied A2A endpoint URL.
        agent_id: Optional agent identifier for proxy-aware routing.
        agent: Optional discovered agent selector, such as an ``@`` handle.
        token: Optional bearer token.
        headers: Additional HTTP headers for the explicit endpoint.
        push_notifications: Whether to include push notification configuration.
        push_receiver: Push notification receiver URL.
        environment_id: Optional Aion Chat account and registry environment.
        control_plane_origin: Optional explicit development API origin.
        request_mode: A2A request mode to use.
        response_mode: Output rendering mode to use.
        message: Message text, or ``-`` to read from standard input.
        files: Paths of files to attach after the message text, in order.
        new_session: Explicitly replace the endpoint's guest identity and access.
    """

    endpoint: Optional[str]
    agent_id: Optional[str]
    agent: Optional[str]
    token: Optional[str]
    headers: dict[str, str]
    push_notifications: bool
    push_receiver: str
    request_mode: str
    response_mode: str
    message: Optional[str]
    new_session: bool = False
    environment_id: Optional[str] = None
    control_plane_origin: Optional[str] = None
    files: tuple[str, ...] = ()

    def to_args(self) -> list[str]:
        """Convert the options to CLI arguments for the standalone UI."""
        args: list[str] = ["run"]

        if self.new_session:
            args.append("--new-session")

        if self.environment_id:
            args.extend(["--env", self.environment_id])
            if self.control_plane_origin:
                args.append(self.control_plane_origin)
        if self.endpoint:
            args.extend(["--url", self.endpoint])
        if self.agent_id:
            args.extend(["--agent-id", self.agent_id])
        if self.agent:
            args.extend(["--agent", self.agent])
        if self.token:
            args.extend(["--token", self.token])
        for key, value in self.headers.items():
            args.extend(["--header", f"{key}={value}"])
        if self.push_notifications:
            args.append("--push-notifications")
            args.extend(["--push-receiver", self.push_receiver])
        args.extend(["--request-mode", self.request_mode])
        args.extend(["--response-mode", self.response_mode])
        for path in self.files:
            args.extend(["--file", path])
        if self.message:
            args.extend([self.message] if self.message == "-" else ["--", self.message])

        return args


def _packaged_resource_root() -> Path:
    """Return the packaged resource directory for bundled chat artifacts."""
    return Path(importlib.resources.files("aion.cli.bin"))


def _platform_binary_name() -> str:
    """Return the packaged binary name for the active platform."""
    system = platform.system().lower()
    machine = platform.machine().lower()

    if system != "darwin":
        raise BinaryResolutionError(
            "chat currently ships macOS artifacts only. "
            f"Unsupported platform: {platform.system()}."
        )

    aliases = {
        "arm64": "darwin-arm64",
        "aarch64": "darwin-arm64",
        "x86_64": "darwin-x64",
        "amd64": "darwin-x64",
    }
    suffix = aliases.get(machine)
    if suffix is None:
        raise BinaryResolutionError(
            "chat does not have a packaged artifact for the current architecture. "
            f"Unsupported machine: {platform.machine()}."
        )

    return f"aion-chat-ui-{suffix}"


def _is_executable(path: Path) -> bool:
    """Return whether a path exists and is executable."""
    return path.exists() and os.access(path, os.X_OK)


def _repo_root_from_checkout() -> Optional[Path]:
    """Infer the repository root when running from a source checkout."""
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "libs" / "aion-chat-ui"
        if candidate.exists():
            return parent
    return None


def _node_version(node_binary: str) -> Optional[str]:
    """Return what ``node --version`` prints, or ``None`` when it cannot be read."""
    try:
        result = subprocess.run(
            [node_binary, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=NODE_VERSION_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


def _node_major(version: str) -> Optional[int]:
    """Return the major number of a ``node --version`` line such as ``v22.3.0``."""
    match = re.match(r"v?(\d+)\.", version)
    return int(match.group(1)) if match else None


def resolve_chat_command(command: str = "aion chat") -> list[str]:
    """Resolve the best available command for running the standalone UI.

    Resolution order:
    1. Source-checkout bundle in ``libs/aion-chat-ui/dist/cli.mjs``, run by ``node``.
    2. Packaged macOS binary inside ``aion.cli.bin``, which needs no Node.js.
    3. Packaged Node bundle ``cli.mjs`` inside ``aion.cli.bin``, run by ``node``.

    A bundle runs on Node.js ``MIN_NODE_MAJOR`` or newer, the range the npm
    package declares. ``node`` on PATH is asked for its version once; an older
    one cannot run a bundle and is reported by its version rather than left
    to fail inside the bundle. A version that cannot be read does not stop
    the launch.

    Args:
        command: The ``aion`` command being run, named in the error.

    Returns:
        The argv prefix that starts the standalone UI.

    Raises:
        BinaryResolutionError: No bundle or binary can run. The message is one
            of three: ``node`` is not on PATH, ``node`` is older than
            ``MIN_NODE_MAJOR``, or the checkout has no built bundle.
    """

    node_binary = shutil.which("node")
    node_version: Optional[str] = None
    node_checked = False

    def node_runs_bundles() -> bool:
        nonlocal node_version, node_checked
        if node_binary is None:
            return False
        if not node_checked:
            node_version = _node_version(node_binary)
            node_checked = True
        major = _node_major(node_version) if node_version else None
        return major is None or major >= MIN_NODE_MAJOR

    repo_root = _repo_root_from_checkout()
    checkout_bundle = (
        repo_root / "libs" / "aion-chat-ui" / "dist" / "cli.mjs" if repo_root else None
    )
    if checkout_bundle and checkout_bundle.exists() and node_runs_bundles():
        return [node_binary, str(checkout_bundle)]

    resource_root = _packaged_resource_root()
    try:
        binary_path = resource_root / _platform_binary_name()
    except BinaryResolutionError:
        binary_path = None

    if binary_path and _is_executable(binary_path):
        return [str(binary_path)]

    packaged_js_bundle = resource_root / "cli.mjs"
    if packaged_js_bundle.exists() and node_runs_bundles():
        return [node_binary, str(packaged_js_bundle)]

    if not packaged_js_bundle.exists() and not (checkout_bundle and checkout_bundle.exists()):
        raise BinaryResolutionError(
            format_hint(
                f"{command} has no built chat bundle to run. "
                "Build and stage it from libs/aion-chat-ui with",
                "npm run prepare:python",
            )
        )
    if node_binary is None:
        raise BinaryResolutionError(
            f"{command} needs Node.js {MIN_NODE_MAJOR} or newer on PATH; none was found."
        )
    raise BinaryResolutionError(
        f"{command} needs Node.js {MIN_NODE_MAJOR} or newer; node on PATH is {node_version}."
    )


def _credential_helper_command() -> list[str]:
    """Return the Python helper command used for chat credential access."""
    return [sys.executable, "-m", "aion.cli.services.chat.credentials"]


def build_chat_environment() -> dict[str, str]:
    """Build the child-process environment for the standalone UI.

    The Python launcher owns Python package updates, so the embedded chat UI
    should not prompt for npm package updates when started through ``aion chat``.

    It also owns credential storage for Python-launched chat sessions. The
    standalone UI normally uses the npm ``@napi-rs/keyring`` dependency, which is
    available for direct ``aio``/``npx`` installs but is not present in Poetry
    environments. ``AION_CHAT_CREDENTIAL_HELPER`` is a JSON-encoded argv array
    for a small Python helper process. The Node UI calls that helper for
    refresh-token get/set/delete operations, letting the Python package depend on
    Python keyring support instead of bundling npm-native keyring artifacts into
    the Python wheel. The helper intentionally uses a Python-specific keyring
    service name, so Python-launched chat does not reuse or modify credentials
    created by the npm ``aio``/``aion-chat`` launch path.
    """
    env = dict(os.environ)
    env[AION_CHAT_SKIP_UPDATE_CHECK_ENV] = "1"
    env[AION_CHAT_CREDENTIAL_HELPER_ENV] = json.dumps(_credential_helper_command())
    return env


def launch_chat_command(
    arguments: list[str],
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> int:
    """Run a bundled CLI command with the Python launcher's credential store.

    Args:
        arguments: Command and arguments to pass to the bundle.
        runner: Subprocess runner.

    Returns:
        The command's exit code.

    Raises:
        BinaryResolutionError: Nothing on this machine can run the bundle; see
            ``resolve_chat_command``.
    """
    aion_command = _AION_COMMANDS.get(arguments[0] if arguments else "chat", "aion chat")
    command = [*resolve_chat_command(aion_command), *arguments]
    return int(runner(command, check=False, env=build_chat_environment()).returncode)


def launch_chat(
    options: ChatLaunchOptions,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> int:
    """Launch the standalone UI and return its exit code.

    Args:
        options: Launch options supplied by the Python CLI.
        runner: Process runner used for testability.

    Returns:
        Exit code from the standalone UI process.
    """
    return launch_chat_command(options.to_args(), runner)


def launch_chat_run(
    options: ChatRunLaunchOptions,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> int:
    """Launch a non-interactive chat request and return its exit code.

    Args:
        options: Headless run options supplied by the Python CLI.
        runner: Process runner used for testability.

    Returns:
        Exit code from the standalone UI process.
    """
    return launch_chat_command(options.to_args(), runner)
