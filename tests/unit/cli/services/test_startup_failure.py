"""How a child process of ``aion serve`` ends when it fails to start.

A failure reply must not let the launcher kill logs that are still queued, and
a configuration error ends the child without a traceback.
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
    with pytest.raises(RuntimeError, match="startup failed before serving"):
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
