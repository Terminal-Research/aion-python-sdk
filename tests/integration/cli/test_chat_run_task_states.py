"""The exit code of ``aio run`` and ``aion chat run`` says how the agent's task ended.

A LangGraph agent served by a real ``aion serve`` ends its task by the text it
gets: ``hello`` completes, ``fail`` raises (``FAILED``) and ``ask`` calls
``interrupt()`` (``INPUT_REQUIRED``). The bundled CLI runs on real Node, both
directly and through the Python launcher, which passes Node's exit code on.
In ``--response-mode a2a`` every stdout line is A2A JSON that a2a-sdk parses:
a ``SendMessageResponse`` for a send, a ``StreamResponse`` per stream event.

The server verifies callers against a local key set (``AION_API_HOST``), and the
CLI presents an anonymous session token signed with that key through
``--token``, so no request leaves the machine (``fixtures/local_only_fetch.mjs``).
"""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from a2a.types import SendMessageResponse, StreamResponse, TaskState
from google.protobuf import json_format

from tests.support.aion_tokens import SigningKey

ROOT = Path(__file__).resolve().parents[3]
BUNDLE = ROOT / "src/aion/cli/bin/cli.mjs"
FIXTURES = Path(__file__).parent / "fixtures"
AGENT_ID = "states"
READY_TIMEOUT_SECONDS = 60
RUN_TIMEOUT_SECONDS = 60

AGENT_SOURCE = '''
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import interrupt


def answer(state: MessagesState) -> dict:
    text = [message for message in state["messages"] if isinstance(message, HumanMessage)][-1].text
    if text == "fail":
        raise RuntimeError("the agent fails on purpose")
    if text == "ask":
        reply = interrupt("Which account?")
        return {"messages": [AIMessage(content=f"answered: {reply}")]}
    return {"messages": [AIMessage(content=f"echo: {text}")]}


builder = StateGraph(MessagesState)
builder.add_node("answer", answer)
builder.add_edge(START, "answer")
builder.add_edge("answer", END)
graph = builder.compile()
'''

AION_YAML = f'''
aion:
  agents:
    {AGENT_ID}:
      path: "./agent.py:graph"
      name: "Task states"
      description: "Ends its task completed, failed or waiting for input"
      version: "1.0.0"
'''


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _base_env(directory: Path) -> dict[str, str]:
    """This shell's basics only: no developer configuration reaches the server or the CLI."""
    env = {name: os.environ[name] for name in ("PATH", "HOME", "LANG", "TMPDIR") if name in os.environ}
    env.update(
        PYTHON_DOTENV_DISABLED="1",
        XDG_CONFIG_HOME=str(directory / "config"),
        AION_CHAT_SKIP_UPDATE_CHECK="1",
    )
    return env


class _KeySet:
    """Serves the JWKS of ``signer`` on a local port, where the server finds its verification keys."""

    def __init__(self, signer: SigningKey) -> None:
        document = json.dumps(signer.jwks()).encode()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the name http.server dispatches on
                self.send_response(200)
                self.send_header("Content-Type", "application/jwk-set+json")
                self.send_header("Content-Length", str(len(document)))
                self.end_headers()
                self.wfile.write(document)

            def log_message(self, format: str, *args) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture(scope="module")
def node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("The chat CLI requires Node 22 or newer")
    return node


@pytest.fixture(scope="module")
def served(node, tmp_path_factory):
    """``aion serve`` of the agent above: its proxy URL, its directory and a token it accepts."""
    directory = tmp_path_factory.mktemp("task-states")
    (directory / "agent.py").write_text(AGENT_SOURCE)
    (directory / "aion.yaml").write_text(AION_YAML)
    signer = SigningKey()
    keys = _KeySet(signer)
    proxy_port, agent_port = _free_port(), _free_port()
    log = (directory / "serve.log").open("w")
    process = subprocess.Popen(
        [
            str(Path(sys.executable).parent / "aion"),
            "serve",
            "--port", str(proxy_port),
            "--port-range-start", str(agent_port),
            "--port-range-end", str(agent_port),
        ],
        cwd=directory,
        env={**_base_env(directory), "AION_API_HOST": keys.url},
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    url = f"http://127.0.0.1:{proxy_port}"
    try:
        deadline = time.monotonic() + READY_TIMEOUT_SECONDS
        while True:
            if process.poll() is not None or time.monotonic() > deadline:
                pytest.fail(f"aion serve did not become healthy:\n{(directory / 'serve.log').read_text()}")
            try:
                health = httpx.get(f"{url}/health/system/", timeout=5)
                if health.status_code == 200 and health.json().get("overall_agents_status") == "healthy":
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.25)
        yield url, directory, signer.session_token()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGINT)
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=10)
        log.close()
        keys.close()


def _run(command: list[str], directory: Path) -> subprocess.CompletedProcess:
    env = _base_env(directory)
    env["PYTHONPATH"] = str(ROOT / "src")
    env["NODE_OPTIONS"] = f"--import={FIXTURES / 'local_only_fetch.mjs'}"
    return subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=RUN_TIMEOUT_SECONDS, check=False
    )


CASES = [
    pytest.param("hello", 0, "echo: hello", None, id="completed"),
    pytest.param(
        "fail", 1, "The agent stopped on an unexpected error.", " ended failed.", id="failed"
    ),
    pytest.param("ask", 3, "Which account?", None, id="input-required"),
]

FINAL_STATES = {
    "hello": TaskState.TASK_STATE_COMPLETED,
    "fail": TaskState.TASK_STATE_FAILED,
    "ask": TaskState.TASK_STATE_INPUT_REQUIRED,
}


def _last_task_state(lines: list[str], request_mode: str) -> int:
    """The task state of the last A2A response line, each line parsed by a2a-sdk."""
    state = TaskState.TASK_STATE_UNSPECIFIED
    for line in lines:
        if request_mode == "send-message":
            response = json_format.Parse(line, SendMessageResponse())
            assert response.WhichOneof("payload") == "task", line
            state = response.task.status.state
            continue
        event = json_format.Parse(line, StreamResponse())
        kind = event.WhichOneof("payload")
        if kind == "task":
            state = event.task.status.state
        elif kind == "status_update":
            state = event.status_update.status.state
    return state


@pytest.mark.parametrize("request_mode", ["send-message", "streaming-message"])
@pytest.mark.parametrize(("text", "code", "reply", "notice"), CASES)
def test_aio_run_exits_with_the_code_of_the_task_state(served, node, request_mode, text, code, reply, notice):
    url, directory, token = served
    result = _run(
        [
            node, str(BUNDLE), "run", "--url", url, "--agent-id", AGENT_ID, "--token", token,
            "--request-mode", request_mode, text,
        ],
        directory,
    )

    assert result.returncode == code, result.stderr
    assert reply in result.stdout
    if notice is None:
        assert "ended" not in result.stderr
    else:
        assert result.stderr.startswith("Task ") and result.stderr.rstrip().endswith(notice), result.stderr


@pytest.mark.parametrize("request_mode", ["send-message", "streaming-message"])
@pytest.mark.parametrize(("text", "code", "reply", "notice"), CASES)
def test_aion_chat_run_prints_a2a_json_and_passes_the_code_on(
    served, request_mode, text, code, reply, notice
):
    url, directory, token = served
    result = _run(
        [
            sys.executable, "-m", "aion.cli", "chat", "run",
            "--url", url, "--agent-id", AGENT_ID, "--token", token,
            "--request-mode", request_mode, "--response-mode", "a2a", text,
        ],
        directory,
    )

    assert result.returncode == code, result.stderr
    assert "ended" not in result.stderr
    lines = result.stdout.splitlines()
    assert lines and (request_mode == "streaming-message" or len(lines) == 1), result.stdout
    assert _last_task_state(lines, request_mode) == FINAL_STATES[text]
    assert reply in result.stdout
    assert "$case" not in result.stdout
