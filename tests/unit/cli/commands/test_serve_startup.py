"""``aion serve`` reports each error in the phase it happened in.

Focus areas:
  - An error raised once the deployment is serving stays out of the startup
    trace and is not reported as a failed start.
  - Agents that stop while serving fail the command, and the startup keeps
    its outcome.
  - A startup failure is logged once with its traceback, whether the command
    or the handler finishes the attempt; a configuration error is logged
    without one.
  - A cancellation before serving still ends the startup attempt.
  - When no agent starts, the command's error says why each did not.
"""

import asyncio
import importlib
import logging
import sys
import types
from types import SimpleNamespace

import asyncclick as click
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider

import aion.core.logging
import aion.server.logging
from aion.cli.handlers.serve import ServeOutcome
from aion.core.exceptions import ConfigurationError
from aion.server.logging.filters import ServerAionContextFilter

serve_module = importlib.import_module("aion.cli.commands.serve")


@pytest.fixture(autouse=True)
def tracing(monkeypatch):
    provider = TracerProvider()
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    yield
    provider.shutdown()


@pytest.fixture
def records(monkeypatch, caplog):
    """Log records with the trace that was current when each was emitted."""
    captured = []

    class _Capture(logging.Handler):
        def emit(self, record):
            ServerAionContextFilter().filter(record)
            captured.append(record)

    monkeypatch.setattr(aion.server.logging, "setup_root_logger", lambda: None)
    monkeypatch.setattr(aion.core.logging, "set_process_role", lambda role: None)
    caplog.set_level(logging.INFO)
    handler = _Capture()
    logging.getLogger().addHandler(handler)
    yield captured
    logging.getLogger().removeHandler(handler)


def _configure(monkeypatch, load=None, run=None, failure_reasons=None):
    """Stand in for the configuration reader and the serve handler."""

    class _Reader:
        def load_and_validate_config(self):
            if load is not None:
                load()
            return SimpleNamespace(agents={"agent": object()})

    class _Handler:
        def __init__(self):
            self.failure_reasons = failure_reasons or {}

        async def run(self, **kwargs):
            return await run(kwargs["startup_span"])

    handlers = types.ModuleType("aion.cli.handlers.serve")
    handlers.ServeHandler = _Handler
    handlers.ServeOutcome = ServeOutcome
    monkeypatch.setitem(sys.modules, "aion.cli.handlers.serve", handlers)
    monkeypatch.setattr(serve_module, "AionConfigReader", _Reader)


async def _serve():
    await serve_module.serve.callback(
        port=None, port_range_start=None, port_range_end=None, startup_timeout=30)


def _messages(records):
    return [record.getMessage() for record in records]


async def test_error_while_serving_stays_out_of_the_startup_trace(monkeypatch, records):
    async def run(startup):
        startup.finish("ready")
        raise RuntimeError("monitor failed while serving")

    _configure(monkeypatch, run=run)
    with pytest.raises(click.ClickException, match="stopped on an error"):
        await _serve()

    ready, = [record for record in records if record.getMessage() == "application.startup ready"]
    stopped, = [record for record in records if "stopped on an error" in record.getMessage()]
    assert ready.trace_id
    assert stopped.trace_id is None
    assert stopped.exc_info
    assert not any("Failed to start server" in message for message in _messages(records))


async def test_agents_stopping_while_serving_fail_the_command_not_the_startup(monkeypatch, records):
    async def run(startup):
        startup.finish("ready")
        return ServeOutcome.AGENTS_STOPPED

    _configure(monkeypatch, run=run)
    with pytest.raises(click.ClickException, match="All agents stopped while serving"):
        await _serve()

    assert "application.startup ready" in _messages(records)
    assert "application.startup failed" not in _messages(records)


async def test_requested_shutdown_ends_the_command_cleanly(monkeypatch, records):
    async def run(startup):
        startup.finish("ready")
        return ServeOutcome.STOPPED

    _configure(monkeypatch, run=run)
    await _serve()


async def test_handler_startup_failure_is_logged_once(monkeypatch, records):
    async def run(startup):
        error = RuntimeError("agents did not start")
        startup.finish("failed", error)
        raise error

    _configure(monkeypatch, run=run)
    with pytest.raises(click.ClickException, match="Unable to start AION system"):
        await _serve()

    assert [record.getMessage() for record in records if record.exc_info] == [
        "application.startup failed: RuntimeError: agents did not start"]


async def test_command_startup_failure_is_logged_once_in_the_startup_trace(monkeypatch, records):
    def load():
        raise ValueError("broken aion.yaml")

    _configure(monkeypatch, load=load)
    with pytest.raises(click.ClickException, match="Unable to start AION system"):
        await _serve()

    failed, = [record for record in records if record.levelno >= logging.ERROR]
    assert failed.getMessage() == "application.startup failed: ValueError: broken aion.yaml"
    assert failed.trace_id
    assert failed.exc_info


async def test_configuration_error_is_logged_without_a_traceback(monkeypatch, records):
    """Its message says what to change, and the command's error line repeats it."""
    def load():
        raise ConfigurationError("POSTGRES_SCHEMA_PREFIX must be letters, digits, _ and -")

    _configure(monkeypatch, load=load)
    with pytest.raises(click.ClickException, match="POSTGRES_SCHEMA_PREFIX must be letters"):
        await _serve()

    assert _messages(records) == [
        "application.startup failed: POSTGRES_SCHEMA_PREFIX must be letters, digits, _ and -"]
    assert not [record for record in records if record.exc_info]


async def test_cancellation_before_serving_ends_the_startup(monkeypatch, records):
    def load():
        raise asyncio.CancelledError()

    _configure(monkeypatch, load=load)
    with pytest.raises(asyncio.CancelledError):
        await _serve()

    assert "application.startup failed: CancelledError" in _messages(records)


async def _not_started(startup):
    startup.finish("failed")
    return ServeOutcome.NOT_STARTED


async def test_the_reason_an_agent_did_not_start_ends_the_command(monkeypatch, records):
    reason = "Cannot connect to the database POSTGRES_URL names: connection refused"
    _configure(monkeypatch, run=_not_started, failure_reasons={"probe": reason})
    with pytest.raises(click.ClickException) as caught:
        await _serve()

    assert caught.value.message == f"Agent 'probe' did not start: {reason}"


async def test_each_agent_that_did_not_start_is_named_with_its_reason(monkeypatch, records):
    _configure(monkeypatch, run=_not_started, failure_reasons={"a": "first reason", "b": "second reason"})
    with pytest.raises(click.ClickException) as caught:
        await _serve()

    assert caught.value.message == "No agent started:\n  a: first reason\n  b: second reason"


async def test_without_a_reported_reason_the_command_points_at_the_log(monkeypatch, records):
    _configure(monkeypatch, run=_not_started)
    with pytest.raises(click.ClickException, match="the errors above say why"):
        await _serve()
