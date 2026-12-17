"""Unified agent representation for AION server.

This module provides the AionAgent class, which serves as a framework-agnostic
representation of an agent in the AION system. It encapsulates agent identity,
configuration, and execution capabilities while delegating framework-specific
operations to adapters.
"""
from __future__ import annotations
import logging

import time
from aion.server.agent.adapters import (
    ExecutionConfig,
    AgentAdapter,
    AgentFrameworkExecutor,
    StateScope,
)
from a2a.server.owner_resolver import OwnerResolver, resolve_user_scope
from aion.server.agent.card import AionAgentCard
from aion.server.constants import build_agent_path
from aion.server.settings import app_settings
from aion.core.config.models import AgentConfig
from aion.core.logging.base import AionLogger
from typing import Any, Optional, TYPE_CHECKING

from .models import AgentMetadata

if TYPE_CHECKING:
    from aion.core.logging.base import AionLogger




class AionAgent:
    """Unified agent representation for all frameworks.

    This is a domain entity that represents an agent in the AION system,
    regardless of the underlying framework (LangGraph, AutoGen, etc.).

    The AionAgent provides a framework-agnostic interface for agent operations
    while delegating framework-specific logic to adapters.

    Architecture:
        - AionAgent: Framework-agnostic domain entity (this class)
        - AgentAdapter: Framework discovery and initialization
        - AgentFrameworkExecutor: Framework-specific execution logic
        - Native agent: Framework's native agent object (encapsulated)

    Note:
        This class is designed for single-agent deployment. For multi-agent
        scenarios, deploy multiple servers behind a proxy.
    """

    def __init__(
            self,
            agent_id: str,
            config: AgentConfig,
            adapter: Optional[AgentAdapter] = None,
            executor: Optional[AgentFrameworkExecutor] = None,
            native_agent: Optional[Any] = None,
            port: Optional[int] = None,
            metadata: Optional[AgentMetadata] = None,
            logger: Optional[AionLogger] = None,
            owner_resolver: OwnerResolver = resolve_user_scope,
    ):
        """Initialize AionAgent.

        Args:
            agent_id: Unique agent identifier
            config: Agent configuration
            adapter: Framework-specific adapter (optional, set during build)
            executor: Framework-specific executor (optional, set during build)
            native_agent: Native framework agent object (optional, set during build)
            port: Port number
            metadata: Optional agent metadata
            logger: Optional AionLogger instance
            owner_resolver: Resolves a request's owner from its
                ``ServerCallContext``. One function for the agent's framework
                state and for its task store: ``AppFactory`` builds the store
                with this same resolver, so a task and the state beside it
                always name the same owner. Defaults to a2a-sdk's
                ``resolve_user_scope`` - the request's trusted user.

        Note:
            You can create an agent with just agent_id and config, then call build()
            to complete initialization. Or use AionAgent.from_adapter() or
            AionAgent.from_config() factory methods for one-step creation.
        """
        self._id = agent_id
        self.port = port
        self._config = config
        self._adapter = adapter
        self._executor = executor
        self._native_agent = native_agent
        self._is_built = False
        self._owner_resolver = owner_resolver

        # Create default metadata if not provided
        if metadata is None:
            metadata = AgentMetadata(created_at=time.time())

        self._metadata = metadata
        self._card: Optional[Any] = None
        self._logger: Optional[AionLogger] = logger

    @property
    def logger(self) -> AionLogger:
        if not self._logger:
            self._logger = logging.getLogger(__name__)
        return self._logger

    @property
    def owner_resolver(self) -> OwnerResolver:
        """How a request's owner is resolved, for framework state and tasks alike."""
        return self._owner_resolver

    @property
    def id(self) -> str:
        """Agent unique identifier."""
        return self._id

    @property
    def port(self):
        """Port number where the agent is running."""
        return self._port

    @port.setter
    def port(self, port: Optional[int]) -> None:
        """Set the port number."""
        if port is None:
            self._port = None
            return

        if not isinstance(port, int):
            raise TypeError("Port must be an integer")

        if port <= 0 or port > 65535:
            raise ValueError("Port number must be between 0 and 65535")
        self._port = port

    @property
    def config(self) -> AgentConfig:
        """Agent configuration."""
        return self._config

    @property
    def is_built(self) -> bool:
        """Check if an agent has been built (a framework discovered and executor created).

        Returns:
            bool: True if the agent is ready for execution, False otherwise
        """
        return self._is_built

    @property
    def framework(self) -> str:
        """Framework name (e.g., 'langgraph', 'adk').

        Derived from the adapter detected during build().
        Returns 'unknown' if the agent is not yet built.
        """
        if self._adapter:
            return self._adapter.framework_name()
        return "unknown"

    @property
    def version(self) -> str:
        """Agent version from configuration."""
        return self._config.version

    @property
    def card(self) -> Any:
        """Agent card with capabilities and metadata.

        Lazy-loaded on first access. Its interfaces carry the agent's address
        behind the proxy whose public address ``AION_PUBLIC_URL`` gives, or,
        without it, the address the server listens on, which reaches the agent
        only from the same machine.
        """
        if self._card is None:
            self._card = AionAgentCard.from_config(
                config=self._config,
                base_url=self.card_url)
        return self._card

    @property
    def card_url(self) -> str:
        """The address the agent card gives clients for the agent's requests."""
        public_url = app_settings.public_url
        if public_url:
            return public_url + build_agent_path(self._id)
        return f"http://{self.host}:{self.port}"

    @property
    def metadata(self) -> AgentMetadata:
        """Agent runtime metadata."""
        return self._metadata

    @property
    def host(self):
        return "0.0.0.0"

    @property
    def supports_context_state_deletion(self) -> bool:
        """Whether the framework executor can delete a context's state.

        Raises:
            RuntimeError: If agent is not built yet
        """
        if not self._is_built:
            raise RuntimeError(f"Agent '{self._id}' is not built yet.")
        return self._executor.supports_state_deletion

    async def delete_context_state(
        self,
        context_id: str,
        *,
        owner_scope: Optional[str],
        gateway: Optional[tuple[str, str]],
    ) -> None:
        """Delete the framework state of one context, keyed by its state owner.

        The state owner is the context's holder rather than any one caller:
        the private owner, or the gateway conversation for a shared context -
        the same ``StateScope`` every execution in the context was given.

        Args:
            context_id: The context whose state is deleted.
            owner_scope: The private context's owner; ignored when
                ``gateway`` is given.
            gateway: The shared context's receiving agent identity and edge
                environment.

        Raises:
            RuntimeError: If agent is not built yet
            UnsupportedOperationError: If the framework cannot delete state.
        """
        if not self._is_built:
            raise RuntimeError(f"Agent '{self._id}' is not built yet.")
        scope = StateScope(agent_id=self._id, owner_scope=owner_scope or "", gateway=gateway)
        await self._executor.delete_state(ExecutionConfig(context_id=context_id, state_scope=scope))

    # ===== Factory Methods =====

    @classmethod
    async def from_adapter(
            cls,
            agent_id: str,
            config: AgentConfig,
            adapter: AgentAdapter,
            native_agent: Any,
            *,
            owner_resolver: OwnerResolver = resolve_user_scope,
    ) -> "AionAgent":
        """Create AionAgent from adapter and native agent.

        This is the primary factory method for creating AionAgent instances.

        Args:
            agent_id: Unique agent identifier
            config: Agent configuration
            adapter: Framework-specific adapter
            native_agent: Native framework agent object (Graph, AssistantAgent, etc.)
            owner_resolver: How a request's owner is resolved; see ``__init__``.

        Returns:
            AionAgent: Unified agent instance

        Raises:
            ValueError: If configuration is invalid
            TypeError: If native_agent cannot be initialized
        """
        logger = logging.getLogger(__name__)
        logger.debug(
            f"Creating AionAgent '{agent_id}' from adapter "
            f"(framework={adapter.framework_name()})"
        )

        # Validate config
        adapter.validate_config(config)

        # Initialize agent (may wrap or transform native_agent)
        initialized_agent = await adapter.initialize_agent(native_agent, config)

        # Create executor
        executor = await adapter.create_executor(initialized_agent, config, agent_id)

        # Create metadata with runtime capabilities
        metadata = AgentMetadata(created_at=time.time())

        agent = cls(
            agent_id=agent_id,
            config=config,
            adapter=adapter,
            executor=executor,
            native_agent=initialized_agent,
            metadata=metadata,
            owner_resolver=owner_resolver,
        )

        logger.info(
            f"AionAgent '{agent_id}' created successfully "
            f"(framework={adapter.framework_name()})"
        )

        return agent

    async def build(self, base_path: Optional[Any] = None) -> "AionAgent":
        """Build the agent by discovering a framework and creating an executor.

        This method completes the agent initialization by:
        1. Loading the agent module from config.path
        2. Auto-detecting the framework using registered adapters
        3. Creating the executor for agent execution

        This allows plugins to be registered before the framework is discovered.

        Args:
            base_path: Optional base path for resolving relative module paths

        Returns:
            AionAgent: Self for method chaining

        Raises:
            RuntimeError: If the agent is already built,
            ValueError: If a path is missing
            NoAdapterFoundError: If no adapter can handle the agent; also a
                ValueError
            AgentModuleNotFoundError: If the agent's module is not found; also
                a FileNotFoundError
            AgentCodeError: If the agent's module raised while it was imported
        """
        if self._is_built:
            raise RuntimeError(f"Agent '{self._id}' is already built")

        from ..adapters.registry import adapter_registry
        from .module_loader import ModuleLoader

        if not self._config.path:
            raise ValueError(f"Agent path is required in configuration for agent '{self._id}'")

        self.logger.debug(f"Building AionAgent '{self._id}' from config (path='{self._config.path}')")

        # Load the module using ModuleLoader
        module_loader = ModuleLoader(base_path=base_path)
        from aion.core.exceptions import AgentCodeError
        from aion.server.agent.exceptions import AgentModuleNotFoundError

        try:
            module, item_name = module_loader.load_from_config_path(self._config.path)
        except AgentCodeError:
            raise
        except Exception as ex:
            raise AgentModuleNotFoundError(f"Cannot load the agent path '{self._config.path}': {ex}") from None

        # Try each registered adapter to discover the agent
        errors = []
        for adapter in adapter_registry.list_adapters():
            try:
                # Try to discover an object in the module using adapter's supported types
                native_agent = module_loader.discover_object(
                    module=module,
                    supported_types=adapter.get_supported_types(),
                    item_name=item_name,
                    preferred_types=adapter.get_preferred_types(),
                )

                # Check if the adapter can handle the discovered agent
                if adapter.can_handle(native_agent):
                    self.logger.debug(
                        f"Auto-detected framework '{adapter.framework_name()}' for agent '{self._id}'"
                    )

                    # Validate config
                    adapter.validate_config(self._config)

                    # Initialize agent (may wrap or transform native_agent)
                    initialized_agent = await adapter.initialize_agent(native_agent, self._config)

                    # Create executor
                    executor = await adapter.create_executor(initialized_agent, self._config, self._id)

                    # Set the components
                    self._adapter = adapter
                    self._executor = executor
                    self._native_agent = initialized_agent
                    self._is_built = True

                    self.logger.info(
                        f"AionAgent '{self._id}' built successfully "
                        f"(framework={adapter.framework_name()})"
                    )

                    return self

            except Exception as ex:
                # Store error and try the next adapter
                errors.append(f"{adapter.framework_name()}: {ex}")
                continue

        # No adapter could handle the agent. Imported here, not at module
        # level: aion.server.plugins imports this module through the factory.
        from aion.server.agent.exceptions import NoAdapterFoundError
        from aion.server.plugins.registry import plugin_registry

        available_frameworks = [_adap.framework_name() for _adap in adapter_registry.list_adapters()]
        raise NoAdapterFoundError(
            agent_id=self._id,
            module_path=self._config.path,
            available_frameworks=available_frameworks,
            errors=errors,
            skipped_plugins=plugin_registry.get_skipped(),
        )

    def get_native_agent(self) -> Any:
        """Get the native framework agent object.

        Warning:
            This breaks framework abstraction. Use only when framework-specific
            operations are required. Prefer the unified API methods.

        Returns:
            Any: Native agent object
        """
        return self._native_agent

    def get_adapter(self) -> AgentAdapter:
        """Get the framework adapter.

        Returns:
            AgentAdapter: Framework-specific adapter
        """
        return self._adapter

    def get_executor(self) -> Optional[AgentFrameworkExecutor]:
        """Get the framework executor.

        Returns:
            The executor the framework's plugin created; None before build().
        """
        return self._executor

    def __repr__(self) -> str:
        """Return string representation of the agent."""
        return (
            f"AionAgent(id={self.id!r}, framework={self.framework!r}, "
            f"version={self.version!r})"
        )

    def __str__(self) -> str:
        """Return human-readable string representation."""
        return f"AionAgent '{self.id}' ({self.framework})"
