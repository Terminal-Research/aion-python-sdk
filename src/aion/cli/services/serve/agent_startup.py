"""Service for starting AION agent processes"""
import logging
import asyncio
import os

from aion.core.config import AionConfig, AgentConfig
from aion.server.services import BaseExecuteService
from aion.server.utils.processes import ProcessManager
from aion.server.opentelemetry.startup import StartupSpan, failure_reason

from aion.cli.utils.port_manager import AionPortManager

logger = logging.getLogger(__name__)


class ServeAgentStartupService(BaseExecuteService):
    """
    Service for starting and managing AION agent processes for the serve command.

    This service handles the initialization and startup of all configured agents,
    creating separate processes for each agent and tracking their startup success.
    """

    async def execute(
            self,
            config: AionConfig,
            process_manager: ProcessManager,
            port_manager: AionPortManager,
            startup_timeout: int = 30
    ) -> tuple[list[str], list[str]]:
        """
        Start all configured agents in separate processes in parallel.

        Args:
            config: AION configuration containing agent definitions
            process_manager: ProcessManager instance to create agent processes
            port_manager: AionPortManager instance with reserved ports
            startup_timeout: Timeout in seconds for startup confirmation (0 to skip)

        Returns:
            tuple: (successful_agents, failed_agents) - lists of agent IDs.
            Why each failed agent did not start is in :attr:`failure_reasons`.
        """
        successful_agents = []
        failed_agents = []
        # Agent ID -> why it did not start, as the agent reported it.
        self.failure_reasons: dict[str, str] = {}

        self.logger.debug(f"Starting {len(config.agents)} AION agents in parallel...")

        # Create tasks for starting all agents in parallel
        tasks = [
            self._start_agent(agent_id, agent_config, process_manager, port_manager, startup_timeout)
            for agent_id, agent_config in config.agents.items()
        ]

        # Wait for all agents to start
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Process results
        for agent_id, result in zip(config.agents.keys(), results):
            if isinstance(result, Exception):
                self.logger.error(f"Agent '{agent_id}' failed with exception: {result}")
                self.failure_reasons.setdefault(agent_id, str(result))
                failed_agents.append(agent_id)
            elif result:
                successful_agents.append(agent_id)
            else:
                failed_agents.append(agent_id)

        return successful_agents, failed_agents

    async def start_agent(
            self,
            agent_id: str,
            agent_config: AgentConfig,
            process_manager: ProcessManager,
            port_manager: AionPortManager,
            startup_timeout: int = 30
    ) -> bool:
        """Start one agent on its reserved port, as :meth:`execute` starts each.

        Used to restart an agent that stopped while the deployment served. Why
        it did not start, when it did not, is in :attr:`failure_reasons`.

        Args:
            agent_id: Unique identifier for the agent
            agent_config: Agent configuration
            process_manager: ProcessManager instance
            port_manager: AionPortManager instance with the agent's port reserved
            startup_timeout: Timeout in seconds for startup confirmation (0 to skip)

        Returns:
            bool: True if the agent confirmed its startup
        """
        self.failure_reasons = {}
        return await self._start_agent(agent_id, agent_config, process_manager, port_manager, startup_timeout)

    async def _start_agent(
            self,
            agent_id: str,
            agent_config: AgentConfig,
            process_manager: ProcessManager,
            port_manager: AionPortManager,
            startup_timeout: int = 30
    ) -> bool:
        """
        Start a single agent in a separate process and wait for startup confirmation.

        Args:
            agent_id: Unique identifier for the agent
            agent_config: Agent configuration
            process_manager: ProcessManager instance
            port_manager: AionPortManager instance
            startup_timeout: Timeout in seconds for startup confirmation (0 to skip)

        Returns:
            bool: True if agent started successfully
        """
        # Get reserved port for this agent
        agent_port = port_manager.get_agent_port(agent_id)
        if agent_port is None:
            self.logger.error(f"No port reserved for agent '{agent_id}'")
            return False

        # Get serialized socket for passing to subprocess
        serialized_socket = port_manager.get_agent_socket_serialized(agent_id)
        if serialized_socket is None:
            self.logger.error(f"Failed to get socket for agent '{agent_id}'")
            return False

        self.logger.debug(f"Passing socket for port {agent_port} to agent '{agent_id}'")

        # Create and start the process with pipe for communication
        # Pass serialized socket to subprocess
        success = process_manager.create_process(
            key=agent_id,
            func=self._agent_wrapper,
            func_kwargs={
                "agent_id": agent_id,
                "agent_config": agent_config,
                "port": agent_port,
                "serialized_socket": serialized_socket,
            },
            use_pipe=True,
            propagate_trace=True,
        )

        if not success:
            self.logger.error(f"Failed to start agent '{agent_id}'")
            return False

        # Skip confirmation check if timeout is 0
        if startup_timeout == 0:
            self.logger.debug(f"Agent '{agent_id}' process started (startup confirmation skipped)")
            return True

        # Wait for startup confirmation from agent server
        self.logger.debug(f"Waiting for agent '{agent_id}' startup confirmation (timeout: {startup_timeout}s)...")
        startup_message = await asyncio.to_thread(
            process_manager.receive_from_process, agent_id, float(startup_timeout)
        )

        if startup_message and startup_message.get("status") == "started":
            self.logger.debug(f"Agent '{agent_id}' started successfully")
            return True
        if startup_message and startup_message.get("status") == "error":
            # The agent has logged the failure itself; the command reports
            # the reason when it gives up.
            self.failure_reasons[agent_id] = startup_message.get("error") or "unknown error"
            return False
        reason = f"the agent process did not confirm its startup within {startup_timeout}s"
        self.logger.error(f"Agent '{agent_id}' did not start: {reason}")
        self.failure_reasons[agent_id] = reason
        return False

    @staticmethod
    def _send_startup_event(agent_id: str, conn):
        """
        Send startup confirmation to parent process.

        Args:
            agent_id: Agent identifier
            conn: Pipe connection to parent process
        """
        if conn is not None:
            try:
                conn.send({"status": "started", "pid": os.getpid(), "agent_id": agent_id})
            except Exception as ex:
                logger.warning(f"Failed to send startup confirmation for agent '{agent_id}': {str(ex)}")

    @staticmethod
    def _agent_wrapper(
        agent_id: str, agent_config: AgentConfig, port: int,
        serialized_socket: tuple, conn=None, startup_context=None,
    ):
        """
        Wrapper function to run agent server in subprocess.

        Args:
            agent_id: Agent identifier
            agent_config: Agent configuration
            port: Port number for this agent
            serialized_socket: Serialized socket from parent process
            conn: Pipe connection to parent process (optional)
            startup_context: Serialized parent trace supplied for this launch.
        """
        startup = StartupSpan("agent.startup", startup_context)
        try:
            from aion.core.logging import set_process_role
            from aion.server.logging import setup_root_logger

            set_process_role("Agent")
            setup_root_logger()
            with startup.activate():
                from aion.server import run_server

            # Reset signal handlers to default in child process
            # This prevents inherited signal handlers from parent process from running
            # which would cause issues with process management (AssertionError in is_alive)
            import signal
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            signal.signal(signal.SIGTERM, signal.SIG_DFL)

            # Create new event loop for this process
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

            try:
                # Run the async server function with startup callback, port, and socket
                loop.run_until_complete(
                    run_server(
                        agent_id=agent_id,
                        agent_config=agent_config,
                        port=port,
                        serialized_socket=serialized_socket,
                        startup_callback=lambda: ServeAgentStartupService._send_startup_event(agent_id, conn),
                        startup_span=startup,
                    )
                )
            finally:
                loop.close()

        except Exception as e:
            if not startup.finished:
                # Logged once, with the traceback only where it helps.
                startup.finish("failed", e)
            elif startup.outcome != "failed":
                # Startup was over: this stopped a serving agent.
                logger.error(f"Agent '{agent_id}' crashed: {str(e)}")
                raise
            # The failed startup is logged. Leave with a failed status but
            # without the traceback multiprocessing prints for an exception
            # that ends the process.
            raise SystemExit(1) from None
        finally:
            if not startup.finished:
                startup.finish("failed")
            if startup.outcome == "failed":
                ServeAgentStartupService._report_failure(agent_id, conn, startup.error)

    @staticmethod
    def _report_failure(agent_id: str, conn, error: BaseException | None) -> None:
        """Tell the launching process why this agent did not start.

        Args:
            agent_id: Agent identifier
            conn: Pipe connection to parent process (optional)
            error: Exception the startup failed on, when there was one.
        """
        # The launcher may terminate us as soon as it sees failure.
        # Drain the failure logs before handing it that permission.
        logging.shutdown()
        if conn is None:
            return
        reason = (
            failure_reason(error) if error is not None
            else "the agent server did not become ready; its log says why"
        )
        try:
            conn.send({"status": "error", "error": reason, "agent_id": agent_id})
        except Exception:
            pass
