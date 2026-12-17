"""Tests for AionAgent and AgentManager.

Focus areas:
  - AionAgent init and property access
  - Port validation (type, range)
  - from_adapter() factory: validates config, initializes, creates executor
  - build() factory: already-built guard, missing path, no adapter, adapter discovery
  - AgentManager: create_agent, set_agent_config, get_agent, clear, Singleton guard
"""
import logging

import time
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aion.server.agent.adapters.interfaces.executor import AgentFrameworkExecutor
from aion.server.agent.adapters.interfaces.agent import AgentAdapter
from aion.server.agent.aion_agent.agent import AionAgent
from aion.server.agent.aion_agent.manager import AgentManager
from aion.server.agent.aion_agent.models import AgentMetadata
from aion.core.config.models import AgentConfig
from aion.core.exceptions import AgentCodeError, ConfigurationError

def _make_config(path: str = "my.module.agent") -> AgentConfig:
    return AgentConfig(path=path, name="Test Agent", version="1.2.3")

def _make_agent(
    agent_id: str = "agent-1",
    config: AgentConfig | None = None,
    **kwargs,
) -> AionAgent:
    return AionAgent(agent_id=agent_id, config=config or _make_config(), **kwargs)

def _make_mock_adapter(framework: str = "test-fw") -> MagicMock:
    adapter = MagicMock(spec=AgentAdapter)
    adapter.framework_name.return_value = framework
    adapter.validate_config.return_value = None
    adapter.initialize_agent = AsyncMock(side_effect=lambda agent, cfg: agent)
    adapter.create_executor = AsyncMock(return_value=MagicMock(spec=AgentFrameworkExecutor))
    adapter.can_handle.return_value = True
    adapter.get_supported_types.return_value = [object]
    return adapter

def _make_mock_executor() -> MagicMock:
    executor = MagicMock(spec=AgentFrameworkExecutor)

    async def _stream(*a, **kw):
        return
        yield  # make it an async generator

    executor.stream = MagicMock(side_effect=_stream)
    executor.resume = MagicMock(side_effect=_stream)
    executor.cancel = AsyncMock(return_value=None)
    return executor

class TestAionAgentInit:
    def test_basic_construction(self):
        """AionAgent initializes with correct id, config, defaults, and unbuilt state."""
        cfg = _make_config()
        agent = AionAgent(agent_id="a1", config=cfg)
        assert agent.id == "a1"
        assert agent.config is cfg
        assert agent.version == "1.2.3"
        assert not agent.is_built
        assert agent.framework == "unknown"
        assert agent.host == "0.0.0.0"

    def test_default_metadata_created(self):
        """AionAgent auto-creates metadata with a created_at timestamp >= construction time."""
        before = time.time()
        agent = _make_agent()
        assert agent.metadata.created_at >= before

    def test_explicit_metadata_preserved(self):
        """AionAgent uses the explicitly provided metadata object."""
        meta = AgentMetadata(created_at=1234567890.0)
        agent = _make_agent(metadata=meta)
        assert agent.metadata.created_at == 1234567890.0

    def test_repr_and_str(self):
        """AionAgent repr and str include the agent id."""
        agent = _make_agent(agent_id="my-agent")
        assert "my-agent" in repr(agent)
        assert "my-agent" in str(agent)

    def test_get_native_agent_returns_none_before_build(self):
        """get_native_agent returns None before the agent has been built."""
        assert _make_agent().get_native_agent() is None

    def test_get_adapter_returns_none_before_build(self):
        """get_adapter returns None before the agent has been built."""
        assert _make_agent().get_adapter() is None

    def test_get_executor_returns_none_before_build(self):
        """get_executor returns None before the agent has been built."""
        assert _make_agent().get_executor() is None

class TestAionAgentPort:
    def test_port_none(self):
        """AionAgent accepts None as a port value."""
        agent = _make_agent(port=None)
        assert agent.port is None

    def test_valid_port(self):
        """AionAgent stores a valid port number."""
        agent = _make_agent(port=8080)
        assert agent.port == 8080

    def test_port_boundary_min(self):
        """AionAgent accepts port 1 as the minimum valid value."""
        agent = _make_agent()
        agent.port = 1
        assert agent.port == 1

    def test_port_boundary_max(self):
        """AionAgent accepts port 65535 as the maximum valid value."""
        agent = _make_agent()
        agent.port = 65535
        assert agent.port == 65535

    def test_port_zero_raises(self):
        """AionAgent raises ValueError when port is set to 0."""
        with pytest.raises(ValueError):
            _make_agent(port=0)

    def test_port_negative_raises(self):
        """AionAgent raises ValueError when port is set to a negative number."""
        with pytest.raises(ValueError):
            _make_agent(port=-1)

    def test_port_over_max_raises(self):
        """AionAgent raises ValueError when port exceeds 65535."""
        with pytest.raises(ValueError):
            _make_agent(port=65536)

    def test_port_non_int_raises(self):
        """AionAgent raises TypeError when port is set to a non-integer value."""
        with pytest.raises(TypeError):
            _make_agent(port="8080")  # type: ignore[arg-type]

class TestAionAgentFromAdapter:
    async def test_creates_agent_with_correct_id(self):
        """from_adapter creates an AionAgent with the specified agent id."""
        adapter = _make_mock_adapter()
        cfg = _make_config()

        with patch("aion.server.agent.aion_agent.agent.logging.getLogger", return_value=MagicMock()):
            agent = await AionAgent.from_adapter("my-id", cfg, adapter, native_agent=object())

        assert agent.id == "my-id"

    async def test_adapter_validate_config_called(self):
        """from_adapter calls adapter.validate_config with the provided config."""
        adapter = _make_mock_adapter()
        cfg = _make_config()

        with patch("aion.server.agent.aion_agent.agent.logging.getLogger", return_value=MagicMock()):
            await AionAgent.from_adapter("a", cfg, adapter, native_agent=object())

        adapter.validate_config.assert_called_once_with(cfg)

    async def test_framework_reflects_adapter(self):
        """from_adapter sets the agent framework to match the adapter's framework_name."""
        adapter = _make_mock_adapter(framework="langgraph")
        cfg = _make_config()

        with patch("aion.server.agent.aion_agent.agent.logging.getLogger", return_value=MagicMock()):
            agent = await AionAgent.from_adapter("a", cfg, adapter, native_agent=object())

        assert agent.framework == "langgraph"

    async def test_agent_has_executor(self):
        """from_adapter produces a built agent that has an executor and stores the adapter."""
        adapter = _make_mock_adapter()
        cfg = _make_config()

        with patch("aion.server.agent.aion_agent.agent.logging.getLogger", return_value=MagicMock()):
            agent = await AionAgent.from_adapter("a", cfg, adapter, native_agent=object())

        assert agent.get_executor() is not None
        assert agent.get_adapter() is adapter

class TestAionAgentBuild:
    async def test_build_raises_if_already_built(self):
        """build raises RuntimeError with 'already built' if called on an already-built agent."""
        executor = _make_mock_executor()
        adapter = _make_mock_adapter()
        agent = _make_agent()
        agent._is_built = True

        with pytest.raises(RuntimeError, match="already built"):
            await agent.build()

    async def test_build_raises_if_no_path(self):
        """build raises ValueError or FileNotFoundError when config.path is empty."""
        cfg = AgentConfig(path="some.path")
        cfg.path = ""  # force empty after construction
        agent = AionAgent(agent_id="a", config=cfg)

        with patch("aion.server.agent.aion_agent.agent.logging.getLogger", return_value=MagicMock()):
            with pytest.raises((ValueError, FileNotFoundError)):
                await agent.build()

    async def test_build_raises_when_no_adapter_matches(self):
        """build raises ValueError with 'No adapter found' when no adapter handles the loaded object."""
        cfg = _make_config(path="aion.core.config.models")
        agent = AionAgent(agent_id="a", config=cfg)
        mock_logger = MagicMock()

        with patch("aion.server.agent.aion_agent.agent.logging.getLogger", return_value=mock_logger):
            with patch("aion.server.agent.adapters.registry.adapter_registry") as mock_registry:
                mock_registry.list_adapters.return_value = []
                with pytest.raises(ValueError, match="No adapter found"):
                    await agent.build()

    async def test_build_succeeds_with_matching_adapter(self):
        """build marks the agent as built and assigns adapter when a matching adapter is found."""
        cfg = _make_config(path="aion.core.config.models")
        agent = AionAgent(agent_id="a", config=cfg)
        mock_logger = MagicMock()
        adapter = _make_mock_adapter()

        with patch("aion.server.agent.aion_agent.agent.logging.getLogger", return_value=mock_logger):
            with patch("aion.server.agent.adapters.registry.adapter_registry") as mock_registry:
                mock_registry.list_adapters.return_value = [adapter]
                with patch("aion.server.agent.aion_agent.module_loader.ModuleLoader") as MockLoader:
                    loader_instance = MagicMock()
                    native = object()
                    loader_instance.load_from_config_path.return_value = (MagicMock(), None)
                    loader_instance.discover_object.return_value = native
                    MockLoader.return_value = loader_instance

                    result = await agent.build()

        assert result is agent
        assert agent.is_built
        assert agent.get_adapter() is adapter

    async def test_build_raises_on_module_load_failure(self):
        """build raises FileNotFoundError when the module loader raises ImportError."""
        cfg = _make_config(path="nonexistent.module.path")
        agent = AionAgent(agent_id="a", config=cfg)
        mock_logger = MagicMock()

        with patch("aion.server.agent.aion_agent.agent.logging.getLogger", return_value=mock_logger):
            with patch("aion.server.agent.adapters.registry.adapter_registry") as mock_registry:
                mock_registry.list_adapters.return_value = []
                with patch("aion.server.agent.aion_agent.module_loader.ModuleLoader") as MockLoader:
                    loader_instance = MagicMock()
                    loader_instance.load_from_config_path.side_effect = ImportError("no module")
                    MockLoader.return_value = loader_instance

                    with pytest.raises(FileNotFoundError) as caught:
                        await agent.build()
        # A path that names nothing is a setting to change, said in one line.
        assert isinstance(caught.value, ConfigurationError)
        assert str(caught.value) == "Cannot load the agent path 'nonexistent.module.path': no module"

    async def test_an_agent_module_that_raises_is_reported_with_its_own_exception(self, tmp_path):
        """Not a missing module: the agent's exception stays the cause, for its traceback."""
        (tmp_path / "graph.py").write_text("raise RuntimeError('boom at import')\n")
        agent = AionAgent(agent_id="a", config=_make_config(path="graph.py:graph"))

        with pytest.raises(AgentCodeError, match="graph.py raised RuntimeError: boom at import") as caught:
            await agent.build(base_path=tmp_path)
        assert isinstance(caught.value.__cause__, RuntimeError)

    async def test_build_returns_self(self):
        """build returns the same AionAgent instance (self)."""
        cfg = _make_config(path="aion.core.config.models")
        agent = AionAgent(agent_id="a", config=cfg)
        mock_logger = MagicMock()
        adapter = _make_mock_adapter()

        with patch("aion.server.agent.aion_agent.agent.logging.getLogger", return_value=mock_logger):
            with patch("aion.server.agent.adapters.registry.adapter_registry") as mock_reg:
                mock_reg.list_adapters.return_value = [adapter]
                with patch("aion.server.agent.aion_agent.module_loader.ModuleLoader") as MockLoader:
                    loader_instance = MagicMock()
                    loader_instance.load_from_config_path.return_value = (MagicMock(), None)
                    loader_instance.discover_object.return_value = object()
                    MockLoader.return_value = loader_instance

                    result = await agent.build()

        assert result is agent

class TestAionAgentCard:
    def test_card_lazy_loaded(self):
        """card property calls AionAgentCard.from_config on first access."""
        agent = _make_agent(port=8080)
        with patch("aion.server.agent.aion_agent.agent.AionAgentCard") as MockCard:
            MockCard.from_config.return_value = MagicMock()
            _ = agent.card
            MockCard.from_config.assert_called_once()

    def test_card_cached_on_second_access(self):
        """card property returns the cached card object on subsequent accesses."""
        agent = _make_agent(port=8080)
        with patch("aion.server.agent.aion_agent.agent.AionAgentCard") as MockCard:
            MockCard.from_config.return_value = MagicMock()
            c1 = agent.card
            c2 = agent.card
            assert c1 is c2
            assert MockCard.from_config.call_count == 1

    def test_card_gives_the_local_address_without_a_public_url(self, monkeypatch):
        """Without AION_PUBLIC_URL the card names the address the server listens on."""
        from aion.server.settings import app_settings

        monkeypatch.setattr(app_settings, "public_url", None)
        agent = _make_agent(port=8080)

        assert agent.card_url == "http://0.0.0.0:8080"
        assert {interface.url for interface in agent.card.supported_interfaces} == {"http://0.0.0.0:8080"}

    @pytest.mark.parametrize(("agent_id", "expected"), [
        ("support-bot", "https://agents.example.com/agents/support-bot"),
        ("support_bot", "https://agents.example.com/agents/support_bot"),
        ("Sales Agent", "https://agents.example.com/agents/Sales%20Agent"),
    ])
    def test_card_gives_the_address_behind_the_public_proxy(self, monkeypatch, agent_id, expected):
        """With AION_PUBLIC_URL both interfaces carry the agent's path behind the proxy."""
        from aion.server.settings import app_settings

        monkeypatch.setattr(app_settings, "public_url", "https://agents.example.com")
        agent = _make_agent(agent_id=agent_id, port=8080)

        assert [interface.url for interface in agent.card.supported_interfaces] == [expected, expected]


class TestAgentManager:
    def setup_method(self):
        # Reset Singleton state between tests
        AgentManager._instances = {}  # type: ignore[attr-defined]
        self.manager = AgentManager(logger=MagicMock())

    def test_initially_no_agent(self):
        """A fresh AgentManager has no agent loaded and is_loaded is False."""
        assert not self.manager.is_loaded
        assert self.manager.agent is None
        assert self.manager.agent_id is None

    def test_set_agent_config(self):
        """set_agent_config stores the agent id and config on the manager."""
        cfg = _make_config()
        self.manager.set_agent_config("agent-42", cfg)
        assert self.manager.agent_id == "agent-42"
        assert self.manager.agent_config is cfg

    async def test_create_agent_returns_aion_agent(self):
        """create_agent returns an AionAgent with the specified id."""
        cfg = _make_config()
        agent = await self.manager.create_agent(agent_id="a1", config=cfg)
        assert isinstance(agent, AionAgent)
        assert agent.id == "a1"

    async def test_create_agent_stores_agent(self):
        """create_agent stores the agent internally so is_loaded becomes True."""
        cfg = _make_config()
        await self.manager.create_agent(agent_id="a1", config=cfg)
        assert self.manager.is_loaded
        assert self.manager.agent is not None

    async def test_create_agent_second_call_raises(self):
        """create_agent raises RuntimeError with 'already loaded' on a second call."""
        cfg = _make_config()
        await self.manager.create_agent(agent_id="a1", config=cfg)
        with pytest.raises(RuntimeError, match="already loaded"):
            await self.manager.create_agent(agent_id="a2", config=cfg)

    async def test_create_agent_no_params_uses_stored_config(self):
        """create_agent with no arguments uses the config set by set_agent_config."""
        cfg = _make_config()
        self.manager.set_agent_config("a1", cfg)
        agent = await self.manager.create_agent()
        assert agent.id == "a1"

    async def test_create_agent_no_params_no_config_raises(self):
        """create_agent with no arguments raises ValueError when no config was stored."""
        with pytest.raises(ValueError):
            await self.manager.create_agent()

    async def test_clear_removes_agent(self):
        """clear removes the stored agent so is_loaded becomes False."""
        cfg = _make_config()
        await self.manager.create_agent(agent_id="a1", config=cfg)
        self.manager.clear()
        assert not self.manager.is_loaded
        assert self.manager.agent is None

    async def test_clear_on_empty_manager_is_noop(self):
        """clear on a manager with no agent does not raise."""
        self.manager.clear()

        assert not self.manager.is_loaded
        assert self.manager.agent is None

    def test_get_agent_returns_none_when_empty(self):
        """get_agent returns None when no agent has been created."""
        assert self.manager.get_agent() is None

    def test_get_agent_raise_when_empty_and_raise_true(self):
        """get_agent raises RuntimeError with 'No agent' when raise_=True and no agent exists."""
        with pytest.raises(RuntimeError, match="No agent"):
            self.manager.get_agent(raise_=True)

    async def test_create_agent_with_port(self):
        """create_agent passes the port to the created AionAgent."""
        cfg = _make_config()
        agent = await self.manager.create_agent(agent_id="a1", config=cfg, port=9090)
        assert agent.port == 9090

    def test_repr_no_agent(self):
        """AgentManager repr includes 'None' when no agent is loaded."""
        assert "None" in repr(self.manager)

    async def test_repr_with_agent(self):
        """AgentManager repr includes the agent id when an agent is loaded."""
        cfg = _make_config()
        await self.manager.create_agent(agent_id="a1", config=cfg)
        assert "a1" in repr(self.manager)
