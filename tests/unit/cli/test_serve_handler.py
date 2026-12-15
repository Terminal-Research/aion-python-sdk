"""Tests for ServeHandler's shutdown path.

Focus areas:
  - A shutdown signal ends monitoring without doing the teardown inside the
    signal handler, and without shutting down twice.
  - Background work started by ``run`` is referenced and its failures observed.
"""

import asyncio
import importlib.util
import signal
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _load_serve_module():
    """Load the real serve handler module, bypassing the suite's stubs.

    ``conftest`` replaces ``aion.cli.handlers`` wholesale with a stand-in — the
    CLI imports it at module load, and the sibling packages it depends on are
    not installed in this isolated environment. The module under test is
    therefore loaded straight from its file, with its collaborators stubbed for
    the duration of the import only: the previous ``sys.modules`` state is put
    back afterwards so the rest of the suite sees the real packages.

    Returns:
        The imported ``serve`` module.
    """
    service_names = (
        "EnvironmentContext",
        "ServeAgentStartupService",
        "ServeEnvironmentPreparerService",
        "ServeMonitoringService",
        "ServeProxyStartupService",
        "ServeShutdownService",
        "AionDeploymentRegisterVersionService",
    )
    stubs: dict[str, dict] = {
        "aion.cli.services": {name: MagicMock for name in service_names},
        "aion.server.utils.processes": {"ProcessManager": object},
        "aion.cli.utils.port_manager": {"AionPortManager": object},
        "aion.cli.utils.cli_messages": {
            "generate_welcome_message": lambda **_kwargs: ""
        },
    }

    saved = {name: sys.modules.get(name) for name in stubs}
    try:
        for name, attributes in stubs.items():
            module = types.ModuleType(name)
            module.__path__ = []  # a package, so submodule imports resolve
            for attribute, value in attributes.items():
                setattr(module, attribute, value)
            sys.modules[name] = module

        path = Path(__file__).resolve().parents[3] / "src/aion/cli/handlers/serve.py"
        spec = importlib.util.spec_from_file_location("serve_under_test", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


serve = _load_serve_module()
ServeHandler = serve.ServeHandler


@pytest.fixture
def handler():
    served = ServeHandler()
    served.process_manager = MagicMock()
    served.config = MagicMock()
    served.successful_agents = ["agent-1"]
    return served


class TestShutdownSignal:
    async def test_signal_only_records_the_request(self, handler):
        """The teardown must not run inside the handler: it blocks the loop for
        as long as the children take to die."""
        handler._request_shutdown(signal.SIGTERM)

        assert handler._shutdown_requested.is_set()
        handler.process_manager.shutdown_all.assert_not_called()

    async def test_monitor_returns_when_shutdown_is_requested(self, handler):
        """Monitoring restarts what stops and never ends by itself; a signal has to break it."""
        never = asyncio.Event()

        async def _forever(**_kwargs):
            await never.wait()

        with patch.object(serve, "ServeMonitoringService") as MockService:
            MockService.return_value.execute = _forever
            monitor = asyncio.ensure_future(handler._monitor())
            await asyncio.sleep(0)
            assert not monitor.done()

            handler._request_shutdown(signal.SIGINT)
            await asyncio.wait_for(monitor, timeout=1.0)

    async def test_monitor_surfaces_a_monitoring_failure(self, handler):
        with patch.object(serve, "ServeMonitoringService") as MockService:
            MockService.return_value.execute = AsyncMock(
                side_effect=RuntimeError("monitor blew up")
            )
            with pytest.raises(RuntimeError, match="monitor blew up"):
                await handler._monitor()

    async def test_monitor_before_startup_is_an_error(self):
        with pytest.raises(RuntimeError):
            await ServeHandler()._monitor()

    async def test_handlers_are_installed_on_the_running_loop(self, handler):
        """Installed on the loop, not via signal.signal, so the callback runs as
        a loop callback rather than between bytecodes."""
        loop = asyncio.get_running_loop()
        with patch.object(loop, "add_signal_handler") as add_handler:
            handler._setup_signal_handlers()

        installed = {call.args[0] for call in add_handler.call_args_list}
        assert installed == {signal.SIGINT, signal.SIGTERM}

    async def test_falls_back_when_the_loop_cannot_install_handlers(self, handler):
        loop = asyncio.get_running_loop()
        with patch.object(loop, "add_signal_handler", side_effect=NotImplementedError):
            with patch.object(serve.signal, "signal") as raw_signal:
                handler._setup_signal_handlers()

        assert raw_signal.call_count == 2


class TestBackgroundTasks:
    async def test_task_is_referenced_until_it_finishes(self, handler):
        started = asyncio.Event()
        proceed = asyncio.Event()

        async def _work():
            started.set()
            await proceed.wait()

        task = asyncio.ensure_future(_work())
        handler._track_background_task(task, "work")

        await started.wait()
        assert task in handler._background_tasks

        proceed.set()
        await task
        await asyncio.sleep(0)
        assert task not in handler._background_tasks

    async def test_failure_is_reported_not_swallowed(self, handler):
        async def _boom():
            raise ConnectionError("aion api unreachable")

        task = asyncio.ensure_future(_boom())
        with patch.object(serve, "logger") as mock_logger:
            handler._track_background_task(task, "deployment version registration")
            with pytest.raises(ConnectionError):
                await task
            await asyncio.sleep(0)

        assert mock_logger.warning.called
        message = mock_logger.warning.call_args.args[0]
        assert "deployment version registration" in message

    async def test_cancelled_task_is_not_reported_as_a_failure(self, handler):
        task = asyncio.ensure_future(asyncio.sleep(10))
        with patch.object(serve, "logger") as mock_logger:
            handler._track_background_task(task, "work")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0)

        assert not mock_logger.warning.called


async def test_each_agent_gets_its_whole_shutdown_budget(handler, monkeypatch):
    """The parent keeps a child alive as long as ``AION_SHUTDOWN_TIMEOUT`` says the child's shutdown can take."""
    from aion.server.settings import app_settings

    monkeypatch.setattr(app_settings, "shutdown_timeout", 7.0)
    execute = AsyncMock(return_value=True)
    monkeypatch.setattr(serve, "ServeShutdownService", lambda: MagicMock(execute=execute))
    handler.port_manager = None
    handler._stop_platform_link = AsyncMock()

    assert await handler.shutdown() is True
    assert execute.await_args.kwargs["timeout"] == 7.0


class TestProxyRestart:
    async def test_monitor_restarts_the_proxy_through_the_handler(self, handler):
        with patch.object(serve, "ServeMonitoringService") as MockService:
            MockService.return_value.execute = AsyncMock(return_value=None)
            await handler._monitor()

        kwargs = MockService.return_value.execute.await_args.kwargs
        assert kwargs["restart_proxy"] == handler._restart_proxy
        assert kwargs["restart_agent"] == handler._restart_agent

    async def test_restart_reuses_the_proxy_port_reservation_and_agents(self, handler):
        handler.port_manager = MagicMock()
        handler.proxy_port = 8080
        handler.proxy_agents = {"agent-1": "http://0.0.0.0:8081"}
        handler.startup_timeout = 12
        with patch.object(serve, "ServeProxyStartupService") as MockService:
            MockService.return_value.execute = AsyncMock(return_value=True)
            assert await handler._restart_proxy() is True

        MockService.return_value.execute.assert_awaited_once_with(
            port=8080,
            agents={"agent-1": "http://0.0.0.0:8081"},
            process_manager=handler.process_manager,
            port_manager=handler.port_manager,
            startup_timeout=12,
        )



class TestAgentRestart:
    async def test_restart_starts_the_agent_on_its_reservation(self, handler):
        handler.port_manager = MagicMock()
        handler.config = MagicMock(agents={"agent-1": "config of agent-1"})
        handler.startup_timeout = 12
        with patch.object(serve, "ServeAgentStartupService") as MockService:
            MockService.return_value.start_agent = AsyncMock(return_value=True)
            assert await handler._restart_agent("agent-1") is True

        MockService.return_value.start_agent.assert_awaited_once_with(
            "agent-1",
            "config of agent-1",
            process_manager=handler.process_manager,
            port_manager=handler.port_manager,
            startup_timeout=12,
        )
        handler.process_manager.remove_process.assert_not_called()

    async def test_a_restart_that_does_not_confirm_stops_its_process(self, handler):
        """Otherwise the next attempt finds the key taken and a process on the socket."""
        handler.port_manager = MagicMock()
        handler.config = MagicMock(agents={"agent-1": "config of agent-1"})
        handler.startup_timeout = 12
        with patch.object(serve, "ServeAgentStartupService") as MockService:
            MockService.return_value.start_agent = AsyncMock(return_value=False)
            assert await handler._restart_agent("agent-1") is False

        handler.process_manager.remove_process.assert_called_once_with("agent-1")

class TestStartupOutcome:
    async def test_run_reports_that_no_agent_started(self, handler):
        """The command turns this into a failing exit status; a clean exit would hide it."""
        handler._setup_signal_handlers = MagicMock()
        handler._startup = AsyncMock(return_value=([], ["agent-1"], False))
        handler.shutdown = AsyncMock()

        assert await handler.run(config=MagicMock()) is serve.ServeOutcome.NOT_STARTED
        handler.shutdown.assert_awaited_once()

    async def test_run_reports_an_agent_that_did_not_start_while_others_did(self, handler):
        """The configuration is the deployment: one agent missing fails the command."""
        handler._setup_signal_handlers = MagicMock()
        handler._startup = AsyncMock(return_value=(["agent-1"], ["agent-2"], False))
        handler._monitor = AsyncMock()
        handler.shutdown = AsyncMock()

        assert await handler.run(config=MagicMock()) is serve.ServeOutcome.NOT_STARTED
        handler._monitor.assert_not_awaited()
        handler.shutdown.assert_awaited_once()

    async def test_run_ends_stopped_once_monitoring_returns(self, handler):
        """Monitoring returns only for a requested shutdown; the startup stays ready."""
        handler._setup_signal_handlers = MagicMock()
        handler._startup = AsyncMock(return_value=(["agent-1"], [], True))
        handler._link_to_platform = AsyncMock()
        handler._monitor = AsyncMock(return_value=None)
        handler.shutdown = AsyncMock()
        startup = serve.StartupSpan("application.startup")

        result = await handler.run(config=MagicMock(), startup_span=startup)

        assert result is serve.ServeOutcome.STOPPED
        assert startup.outcome == "ready"
        handler.shutdown.assert_awaited_once()
