"""Service for monitoring and restarting AION processes"""
import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Optional

from aion.server.services import BaseExecuteService
from aion.server.utils.processes import ProcessManager


@dataclass
class _AgentRestarts:
    """Restart state of one agent: how many attempts in a row, and what is pending."""

    attempts: int = 0
    """Restarts since the agent last served for ``stable_after`` seconds."""
    started_at: float = 0.0
    """Monotonic time the running process started serving."""
    due_at: Optional[float] = None
    """Monotonic time the next restart is due; None when none is scheduled."""
    task: Optional[asyncio.Task] = None
    """The restart in progress, until it confirms or fails."""


class ServeMonitoringService(BaseExecuteService):
    """
    Service for monitoring running AION serve processes and restarting them.

    Every ``check_interval`` seconds it looks at the agent and proxy processes.
    An agent that stopped is started again on its reserved socket, after a
    pause that doubles with each restart in a row (``restart_delays``); an
    agent that served for ``stable_after`` seconds starts over from the first
    pause. Requests that reach the agent's port meanwhile wait in the socket's
    queue for the new process. A proxy that stopped while agents run is
    started again at once.
    """

    check_interval: float = 1.0
    """Seconds between two checks of the managed processes."""

    restart_delays: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0)
    """Pause before each restart in a row of one agent; the last one repeats."""

    stable_after: float = 60.0
    """Seconds an agent serves after which its next restart pauses the least again."""

    async def execute(
        self,
        successful_agents: list[str],
        proxy_started: bool,
        process_manager: ProcessManager,
        restart_proxy: Callable[[], Awaitable[bool]],
        restart_agent: Callable[[str], Awaitable[bool]],
    ) -> None:
        """
        Monitor running processes and restart the ones that stop, until cancelled.

        Args:
            successful_agents: List of successfully started agent IDs
            proxy_started: Whether proxy was started initially
            process_manager: ProcessManager instance
            restart_proxy: Starts the proxy again on its reserved port;
                resolves to True once the new proxy confirms its startup
            restart_agent: Starts the agent of the given ID again on its
                reserved port; resolves to True once it confirms its startup
        """
        proxy_alive = proxy_started
        now = time.monotonic()
        agents = {agent_id: _AgentRestarts(started_at=now) for agent_id in successful_agents}

        try:
            while True:
                await asyncio.sleep(self.check_interval)
                now = time.monotonic()

                for agent_id, state in agents.items():
                    self._check_agent(agent_id, state, process_manager, restart_agent, now)

                # Clean up any dead processes
                process_manager.cleanup_dead_processes()

                # Check proxy status
                if proxy_alive:
                    proxy_info = process_manager.get_process_info("proxy")
                    proxy_alive = proxy_info and proxy_info.process.is_alive()

                # Restart proxy if it died
                if proxy_started and not proxy_alive:
                    self.logger.warning("Proxy server died, attempting to restart...")
                    if await restart_proxy():
                        self.logger.debug("Proxy server restarted successfully")
                        proxy_alive = True
                    else:
                        self.logger.error("Failed to restart proxy server")
                        proxy_alive = False

        except KeyboardInterrupt:
            self.logger.debug("Received shutdown signal...")
        finally:
            restarts = [state.task for state in agents.values() if state.task is not None]
            for task in restarts:
                task.cancel()
            await asyncio.gather(*restarts, return_exceptions=True)

    def _check_agent(
        self,
        agent_id: str,
        state: _AgentRestarts,
        process_manager: ProcessManager,
        restart_agent: Callable[[str], Awaitable[bool]],
        now: float,
    ) -> None:
        """Advance one agent's restart: note a stop, schedule a restart, start a due one.

        Called before dead processes are cleaned up, so a stopped agent's exit
        code is still there to log.
        """
        if state.task is not None:
            if not state.task.done():
                return
            state.task = None

        info = process_manager.get_process_info(agent_id)
        if info is not None and info.process.is_alive():
            if state.attempts and now - state.started_at >= self.stable_after:
                state.attempts = 0
            return

        if state.due_at is None:
            delay = self.restart_delays[min(state.attempts, len(self.restart_delays) - 1)]
            state.due_at = now + delay
            exit_code = info.process.exitcode if info is not None else None
            stopped = f"stopped (exit code {exit_code})" if exit_code is not None else "is not running"
            self.logger.warning(f"Agent '{agent_id}' {stopped}; restarting it in {delay:g} s")
            return

        if now >= state.due_at:
            state.due_at = None
            state.attempts += 1
            state.task = asyncio.create_task(self._restart(agent_id, state, restart_agent))

    async def _restart(
        self,
        agent_id: str,
        state: _AgentRestarts,
        restart_agent: Callable[[str], Awaitable[bool]],
    ) -> None:
        """Restart one agent and say how it went as soon as it is known."""
        try:
            restarted = await restart_agent(agent_id)
        except Exception as error:
            self.logger.warning(f"Agent '{agent_id}' did not restart: {error}")
            return
        if restarted:
            state.started_at = time.monotonic()
            self.logger.info(f"Agent '{agent_id}' restarted")
        else:
            self.logger.warning(f"Agent '{agent_id}' did not restart")
