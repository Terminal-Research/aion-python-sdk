"""How a child process of ``aion serve`` ends when it fails to start.

A failure reply must not let the launcher kill logs that are still queued, and
a configuration error ends the child without a traceback. Whatever ends the
startup, the launcher learns why.
"""

import asyncio
import logging
import signal
from unittest.mock import Mock

import pytest

from aion.cli.services.serve.agent_startup import ServeAgentStartupService
from aion.cli.services.serve.proxy_startup import ServeProxyStartupService
from aion.core.exceptions import ConfigurationError


@pytest.mark.parametrize("role", ["agent", "proxy"])
def test_child_drains_failure_logs_before_notifying_the_launcher(monkeypatch, role):
    import aion.server
    import aion.server.logging
    import aion.proxy

    order = []
    monkeypatch.setattr(logging, "shutdown", lambda: order.append("logs drained"))
    monkeypatch.setattr(aion.server.logging, "setup_root_logger", lambda: None)
    monkeypatch.setattr(signal, "signal", lambda *args: None)
    monkeypatch.setattr(asyncio, "new_event_loop", Mock(return_value=Mock()))
    monkeypatch.setattr(asyncio, "set_event_loop", lambda loop: None)
    conn = Mock()
    conn.send.side_effect = lambda message: order.append("failure reported")

    def fail(*args, **kwargs):
        raise RuntimeError("startup failed before serving")

    monkeypatch.setattr(aion.server, "run_server", fail)
    monkeypatch.setattr(aion.proxy, "AionAgentProxyServer", fail)
    # The agent has logged its failure, traceback included, and leaves
    # without the second traceback multiprocessing would print.
    with pytest.raises(SystemExit if role == "agent" else RuntimeError):
        if role == "agent":
            ServeAgentStartupService._agent_wrapper("probe", Mock(), 8000, None, conn)
        else:
            ServeProxyStartupService._proxy_wrapper(8000, {}, conn=conn)
    assert order == ["logs drained", "failure reported"]


@pytest.mark.parametrize("role", ["agent", "proxy"])
def test_child_ends_on_a_configuration_error_with_a_failed_status_and_no_traceback(monkeypatch, role):
    """multiprocessing prints a traceback for an exception that leaves the child, not for SystemExit."""
    import aion.server
    import aion.server.logging
    import aion.proxy

    monkeypatch.setattr(logging, "shutdown", lambda: None)
    monkeypatch.setattr(aion.server.logging, "setup_root_logger", lambda: None)
    monkeypatch.setattr(signal, "signal", lambda *args: None)
    monkeypatch.setattr(asyncio, "new_event_loop", Mock(return_value=Mock()))
    monkeypatch.setattr(asyncio, "set_event_loop", lambda loop: None)
    conn = Mock()

    def fail(*args, **kwargs):
        raise ConfigurationError("POSTGRES_URL is invalid: expected postgresql://")

    monkeypatch.setattr(aion.server, "run_server", fail)
    monkeypatch.setattr(aion.proxy, "AionAgentProxyServer", fail)
    with pytest.raises(SystemExit) as caught:
        if role == "agent":
            ServeAgentStartupService._agent_wrapper("probe", Mock(), 8000, None, conn)
        else:
            ServeProxyStartupService._proxy_wrapper(8000, {}, conn=conn)
    assert caught.value.code == 1
    reply, = [call.args[0] for call in conn.send.call_args_list]
    assert reply["status"] == "error"
    assert reply["error"] == "POSTGRES_URL is invalid: expected postgresql://"


def test_an_agent_that_stops_its_own_startup_tells_the_launcher_why(monkeypatch):
    """The server logs the failure, ends its startup and exits; the reason still reaches the CLI."""
    import aion.server
    import aion.server.logging

    monkeypatch.setattr(logging, "shutdown", lambda: None)
    monkeypatch.setattr(aion.server.logging, "setup_root_logger", lambda: None)
    monkeypatch.setattr(signal, "signal", lambda *args: None)
    monkeypatch.setattr(asyncio, "new_event_loop", Mock(return_value=Mock()))
    monkeypatch.setattr(asyncio, "set_event_loop", lambda loop: None)
    conn = Mock()

    def serve(*, startup_span, **kwargs):
        startup_span.finish("failed", ConfigurationError("Cannot connect to the database POSTGRES_URL names"))
        raise SystemExit(1)

    monkeypatch.setattr(aion.server, "run_server", serve)
    with pytest.raises(SystemExit):
        ServeAgentStartupService._agent_wrapper("probe", Mock(), 8000, None, conn)
    reply, = [call.args[0] for call in conn.send.call_args_list]
    assert reply == {
        "status": "error", "error": "Cannot connect to the database POSTGRES_URL names", "agent_id": "probe"}


@pytest.mark.parametrize(("message", "reason"), [
    ({"status": "error", "error": "Cannot connect to the database", "agent_id": "probe"},
     "Cannot connect to the database"),
    (None, "the agent process did not confirm its startup within 5s"),
])
async def test_the_launcher_keeps_why_an_agent_did_not_start(message, reason):
    process_manager = Mock()
    process_manager.create_process.return_value = True
    process_manager.receive_from_process.return_value = message
    port_manager = Mock()
    port_manager.get_agent_port.return_value = 8001
    service = ServeAgentStartupService()

    started, failed = await service.execute(
        config=Mock(agents={"probe": Mock()}), process_manager=process_manager,
        port_manager=port_manager, startup_timeout=5,
    )

    assert (started, failed) == ([], ["probe"])
    assert service.failure_reasons == {"probe": reason}
