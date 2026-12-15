"""The serve monitor restarts what stops: an agent after a growing pause, the proxy at once.

Focus areas:
  - A stopped agent is restarted after the first pause, and a restart that
    does not confirm is tried again after a longer one.
  - An agent that served long enough starts over from the first pause.
  - A dead proxy is restarted through the callback, and a failed restart is
    tried again on the next check.
  - Monitoring runs until cancelled, cancelling a restart in progress.
"""

import asyncio
import logging
from types import SimpleNamespace

import pytest

from aion.cli.services.serve.monitoring import ServeMonitoringService


class _Processes:
    """Process manager whose processes die or start as a test scripts."""

    def __init__(self, **alive):
        self.alive = alive
        self.exit_codes = {}

    def cleanup_dead_processes(self):
        self.alive = {key: value for key, value in self.alive.items() if value}

    def get_process_info(self, key):
        if key not in self.alive:
            return None
        return SimpleNamespace(process=SimpleNamespace(
            is_alive=lambda: self.alive.get(key, False),
            exitcode=self.exit_codes.get(key),
        ))


class _Clock:
    """The monitor's clock and pause: each check moves the clock by ``step`` seconds.

    Patched into the monitor's module only, so the event loop and the test's
    own timeout keep the real clock.
    """

    def __init__(self, step: float = 0.5):
        self.now = 1000.0
        self.step = step
        self.on_tick = None

    def monotonic(self):
        return self.now

    async def sleep(self, delay):
        if self.on_tick is not None:
            self.on_tick()
        self.now += self.step
        await asyncio.sleep(0)


@pytest.fixture
def clock(monkeypatch):
    from aion.cli.services.serve import monitoring

    clock = _Clock()
    monkeypatch.setattr(monitoring, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(monitoring, "asyncio", SimpleNamespace(
        sleep=clock.sleep, create_task=asyncio.create_task, gather=asyncio.gather, Task=asyncio.Task,
    ))
    return clock


@pytest.fixture
def monitor():
    return ServeMonitoringService()


async def _run_until(monitor, done, **kwargs):
    """Run the monitor until ``done()`` holds, then cancel it as a shutdown does."""
    task = asyncio.ensure_future(monitor.execute(**kwargs))
    try:
        async with asyncio.timeout(5):
            while not done():
                await asyncio.sleep(0)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return task


async def _proxy_alive():
    return True


async def test_a_stopped_agent_is_restarted_after_the_first_pause(monitor, clock, caplog):
    processes = _Processes(agent=False, proxy=True)
    processes.exit_codes["agent"] = -9
    restarted_at = []

    async def restart_agent(agent_id):
        restarted_at.append(clock.now)
        processes.alive[agent_id] = True
        return True

    clock.step = 0.25
    with caplog.at_level(logging.INFO):
        await _run_until(
            monitor, lambda: "Agent 'agent' restarted" in caplog.text,
            successful_agents=["agent"], proxy_started=True, process_manager=processes,
            restart_proxy=_proxy_alive, restart_agent=restart_agent,
        )

    assert len(restarted_at) == 1
    assert restarted_at[0] - 1000.25 >= ServeMonitoringService.restart_delays[0]
    assert "Agent 'agent' stopped (exit code -9); restarting it in 1 s" in caplog.text


async def test_a_restart_in_a_row_pauses_longer(monitor, clock, caplog):
    processes = _Processes(agent=False, proxy=True)
    attempts = []

    async def restart_agent(agent_id):
        attempts.append(clock.now)
        return False

    with caplog.at_level(logging.WARNING):
        await _run_until(
            monitor, lambda: len(attempts) == 3,
            successful_agents=["agent"], proxy_started=True, process_manager=processes,
            restart_proxy=_proxy_alive, restart_agent=restart_agent,
        )

    gaps = [later - earlier for earlier, later in zip(attempts, attempts[1:])]
    assert gaps[0] >= 2 and gaps[1] >= 4 and gaps[1] > gaps[0]
    assert caplog.text.count("Agent 'agent' did not restart") >= 2
    assert "restarting it in 2 s" in caplog.text and "restarting it in 4 s" in caplog.text


def test_the_pause_doubles_up_to_a_minute():
    delays = ServeMonitoringService.restart_delays
    assert delays[0] == 1 and delays[-1] == 60
    assert list(delays) == sorted(delays)


async def test_an_agent_that_served_long_enough_starts_over_from_the_first_pause(monitor, clock, caplog):
    processes = _Processes(agent=False, proxy=True)
    restarts = []

    async def restart_agent(agent_id):
        restarts.append(clock.now)
        processes.alive[agent_id] = True
        return True

    def serve_a_long_while_then_stop():
        if processes.alive.get("agent") and clock.now - restarts[-1] >= monitor.stable_after + 1:
            processes.alive["agent"] = False

    clock.on_tick = serve_a_long_while_then_stop
    with caplog.at_level(logging.WARNING):
        await _run_until(
            monitor, lambda: len(restarts) == 3,
            successful_agents=["agent"], proxy_started=True, process_manager=processes,
            restart_proxy=_proxy_alive, restart_agent=restart_agent,
        )

    assert "restarting it in 2 s" not in caplog.text
    assert caplog.text.count("restarting it in 1 s") == 3


async def test_dead_proxy_is_restarted_until_it_confirms(monitor, clock):
    processes = _Processes(agent=True, proxy=False)
    attempts = []

    async def restart_proxy():
        attempts.append(len(attempts))
        if len(attempts) == 2:
            processes.alive["proxy"] = True
            return True
        return False

    async def restart_agent(agent_id):
        return True

    await _run_until(
        monitor, lambda: len(attempts) == 2,
        successful_agents=["agent"], proxy_started=True, process_manager=processes,
        restart_proxy=restart_proxy, restart_agent=restart_agent,
    )

    assert attempts == [0, 1]


async def test_proxy_that_never_started_is_not_restarted(monitor, clock):
    processes = _Processes(agent=True)
    checks = []
    processes.cleanup_dead_processes = lambda: checks.append(None)
    restarted = []

    async def restart_proxy():
        restarted.append(None)
        return True

    async def restart_agent(agent_id):
        return True

    await _run_until(
        monitor, lambda: len(checks) == 3,
        successful_agents=["agent"], proxy_started=False, process_manager=processes,
        restart_proxy=restart_proxy, restart_agent=restart_agent,
    )

    assert restarted == []


async def test_cancelling_the_monitor_cancels_a_restart_in_progress(monitor, clock):
    processes = _Processes(agent=False, proxy=True)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def restart_agent(agent_id):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    clock.step = 1
    await _run_until(
        monitor, started.is_set,
        successful_agents=["agent"], proxy_started=True, process_manager=processes,
        restart_proxy=_proxy_alive, restart_agent=restart_agent,
    )

    assert cancelled.is_set()
