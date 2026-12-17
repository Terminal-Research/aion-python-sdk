"""The frameworks the scenarios run against, and where they differ.

Adding a framework is: an agent package under ``agents/`` that answers the
whole command contract, an entry in ``FRAMEWORKS``, and a line in
``UNSUPPORTED`` for anything the framework genuinely cannot do. Tests never
branch on the framework name.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "Framework",
    "FRAMEWORKS",
    "FRAMEWORKS_BY_NAME",
    "NATIVE_AGENTS",
    "NATIVE_AGENTS_BY_NAME",
    "PREBUILT_AGENTS",
    "APPROVAL_AGENTS",
    "STRUCTURED_RESPONSE_AGENTS",
    "SUBGRAPH_AGENTS",
    "PARALLEL_AGENTS",
    "FILE_INLINING_AGENTS",
    "REFUSED_FILES_AGENTS",
    "ASYNC_FACTORY_AGENTS",
    "SEQUENCE_AGENTS",
    "LOOP_AGENTS",
    "TRANSFER_AGENTS",
    "APP_AGENTS",
    "WORKFLOW_AGENTS",
    "ENTRYPOINT_AGENTS",
    "NATIVE_UNSUPPORTED",
    "native_unsupported_reason",
    "Since",
    "NATIVE_SINCE",
    "native_since",
    "UNSUPPORTED",
    "unsupported_reason",
    "DIVERGENCES",
    "divergence_reason",
    "NO_EVENT_ROUTER",
    "no_event_router_reason",
    "implemented_commands",
    "agents_root",
]


@dataclass(frozen=True)
class Framework:
    """One agent framework under test.

    Attributes:
        name: Short name, used in test ids and on the command line.
        agent_package: Import path of the agent package shipped for it.
        agent_entry: ``<file>:<factory>`` inside that package, as
            ``aion.yaml`` spells it.
        sdk_extras: SDK extras this framework's server side needs.
    """

    name: str
    agent_package: str
    agent_entry: str
    sdk_extras: tuple[str, ...]

    @property
    def package_dir(self) -> Path:
        """Directory of the agent package on disk."""
        return agents_root() / self.agent_package.rsplit(".", 1)[-1]

    @property
    def agent_path(self) -> str:
        """Absolute ``path`` for this agent in a rendered ``aion.yaml``."""
        file_name, _, factory = self.agent_entry.partition(":")
        return f"{self.package_dir / file_name}:{factory}"


def agents_root() -> Path:
    """Directory holding the agent packages."""
    return Path(__file__).resolve().parent / "agents"


FRAMEWORKS: tuple[Framework, ...] = (
    Framework(
        name="langgraph",
        agent_package="tests.scenarios.agents.langgraph_core",
        agent_entry="graph.py:create_graph",
        sdk_extras=("langgraph-server",),
    ),
    Framework(
        name="adk",
        agent_package="tests.scenarios.agents.adk_core",
        agent_entry="agent.py:create_agent",
        sdk_extras=("adk-server",),
    ),
)

FRAMEWORKS_BY_NAME: dict[str, Framework] = {framework.name: framework for framework in FRAMEWORKS}


NATIVE_AGENTS: tuple[Framework, ...] = (
    # The second agent of each framework, for tests/scenarios/native: an
    # ordinary agent on the framework's own path - a model, a tool, the
    # framework's loop and memory - with none of the Aion authoring API. It
    # answers no part of the command contract, which is why it is not in
    # FRAMEWORKS: the matrix would hold it to every command there. Same
    # names as there, so FRAMEWORK= selects it the same way.
    Framework(
        name="langgraph",
        agent_package="tests.scenarios.agents.langgraph_native",
        agent_entry="graph.py:create_graph",
        sdk_extras=("langgraph-server",),
    ),
    Framework(
        name="adk",
        agent_package="tests.scenarios.agents.adk_native",
        agent_entry="agent.py:create_agent",
        sdk_extras=("adk-server",),
    ),
)

NATIVE_AGENTS_BY_NAME: dict[str, Framework] = {agent.name: agent for agent in NATIVE_AGENTS}


PREBUILT_AGENTS: dict[str, Framework] = {
    # The framework's one-call agent factory, where it has one, served as its
    # own agent: `native/test_prebuilt_agent.py`. It arrives compiled, which
    # is a different road through the adapter than the native StateGraph.
    "langgraph": Framework(
        name="langgraph",
        agent_package="tests.scenarios.agents.langgraph_native",
        agent_entry="graph.py:create_prebuilt_agent",
        sdk_extras=("langgraph-server",),
    ),
}


APPROVAL_AGENTS: dict[str, Framework] = {
    # The prebuilt agent with langchain's HumanInTheLoopMiddleware, served as
    # its own agent: `native/test_approval_middleware.py`. The middleware asks
    # with interrupt() for a decision whose schema the server derives and
    # checks the reply against.
    "langgraph": Framework(
        name="langgraph",
        agent_package="tests.scenarios.agents.langgraph_native",
        agent_entry="graph.py:create_approval_agent",
        sdk_extras=("langgraph-server",),
    ),
}


SUMMARIZING_AGENTS: dict[str, Framework] = {
    # The prebuilt agent with langchain's SummarizationMiddleware, which calls
    # the model for itself: `native/test_prebuilt_agent.py`.
    "langgraph": Framework(
        name="langgraph",
        agent_package="tests.scenarios.agents.langgraph_native",
        agent_entry="graph.py:create_summarizing_agent",
        sdk_extras=("langgraph-server",),
    ),
}


STRUCTURED_RESPONSE_AGENTS: dict[str, dict[str, Framework]] = {
    # An agent that answers with an object of a schema, one per way it gets
    # the model to answer in the schema: `native/test_structured_response.py`.
    "langgraph": {
        "tool": Framework(
            name="langgraph",
            agent_package="tests.scenarios.agents.langgraph_native",
            agent_entry="graph.py:create_tool_strategy_agent",
            sdk_extras=("langgraph-server",),
        ),
        "provider": Framework(
            name="langgraph",
            agent_package="tests.scenarios.agents.langgraph_native",
            agent_entry="graph.py:create_provider_strategy_agent",
            sdk_extras=("langgraph-server",),
        ),
    },
    # An LlmAgent with an `output_schema`: with a tool, answering through ADK's
    # `set_model_response`; without one, writing JSON by the schema.
    "adk": {
        "tool": Framework(
            name="adk",
            agent_package="tests.scenarios.agents.adk_native",
            agent_entry="agent.py:create_tool_strategy_agent",
            sdk_extras=("adk-server",),
        ),
        "provider": Framework(
            name="adk",
            agent_package="tests.scenarios.agents.adk_native",
            agent_entry="agent.py:create_provider_strategy_agent",
            sdk_extras=("adk-server",),
        ),
    },
}


SUBGRAPH_AGENTS: dict[str, Framework] = {
    # A graph whose one node is a graph of its own, served as its own agent:
    # `native/test_subgraph.py`. What runs one level down - a model call, the
    # Aion authoring calls - reaches the adapter under the subgraph's
    # namespace, which is a different road than a node of the parent graph.
    "langgraph": Framework(
        name="langgraph",
        agent_package="tests.scenarios.agents.langgraph_subgraph",
        agent_entry="graph.py:create_graph",
        sdk_extras=("langgraph-server",),
    ),
}


PARALLEL_AGENTS: dict[str, Framework] = {
    # An agent with two branches whose models stream at once, served as its
    # own agent: `native/test_parallel_streams.py`. Parallel nodes of a graph
    # on LangGraph, the sub-agents of a ParallelAgent on ADK.
    "langgraph": SUBGRAPH_AGENTS["langgraph"],
    "adk": Framework(
        name="adk",
        agent_package="tests.scenarios.agents.adk_parallel",
        agent_entry="agent.py:create_agent",
        sdk_extras=("adk-server",),
    ),
}


FILE_INLINING_AGENTS: dict[str, Framework] = {
    # The native agent with the one Aion call that sends the files of a
    # conversation to its model by their content, served as its own agent:
    # `native/test_stored_files.py`, on a deployment that stores files.
    "langgraph": Framework(
        name="langgraph",
        agent_package="tests.scenarios.agents.langgraph_native",
        agent_entry="graph.py:create_file_inlining_graph",
        sdk_extras=("langgraph-server",),
    ),
    "adk": Framework(
        name="adk",
        agent_package="tests.scenarios.agents.adk_native",
        agent_entry="agent.py:create_file_inlining_agent",
        sdk_extras=("adk-server",),
    ),
}


REFUSED_FILES_AGENTS: dict[str, Framework] = {
    # The native agent with its model behind the SDK's model class, which
    # leaves out a file the model refuses, served as its own agent:
    # `native/test_refused_files.py`, on a deployment that stores files.
    "langgraph": Framework(
        name="langgraph",
        agent_package="tests.scenarios.agents.langgraph_native",
        agent_entry="graph.py:create_refused_files_graph",
        sdk_extras=("langgraph-server",),
    ),
    "adk": Framework(
        name="adk",
        agent_package="tests.scenarios.agents.adk_native",
        agent_entry="agent.py:create_refused_files_agent",
        sdk_extras=("adk-server",),
    ),
}


ASYNC_FACTORY_AGENTS: dict[str, Framework] = {
    # The native agent returned by an `async def` factory, served as its own
    # agent: `native/test_async_factory.py`. The server has to await the
    # factory before it has an agent to serve.
    "langgraph": Framework(
        name="langgraph",
        agent_package="tests.scenarios.agents.langgraph_native",
        agent_entry="graph.py:create_async_graph",
        sdk_extras=("langgraph-server",),
    ),
    "adk": Framework(
        name="adk",
        agent_package="tests.scenarios.agents.adk_native",
        agent_entry="agent.py:create_async_agent",
        sdk_extras=("adk-server",),
    ),
}


SEQUENCE_AGENTS: dict[str, Framework] = {
    # A sequence of agents whose first step asks the user, served as its own
    # agent: `native/test_sequence_pause.py`. Resuming a pause inside a
    # workflow agent is a different road than resuming a single agent.
    "adk": Framework(
        name="adk",
        agent_package="tests.scenarios.agents.adk_sequence",
        agent_entry="agent.py:create_agent",
        sdk_extras=("adk-server",),
    ),
}


LOOP_AGENTS: dict[str, Framework] = {
    # A loop of agents whose first step asks the user, served as its own
    # agent: `native/test_loop_pause.py`. A loop starts its steps again after
    # the last one, so resuming a pause in it has to carry on the round and
    # the rounds after it.
    "adk": Framework(
        name="adk",
        agent_package="tests.scenarios.agents.adk_loop",
        agent_entry="agent.py:create_agent",
        sdk_extras=("adk-server",),
    ),
}


TRANSFER_AGENTS: dict[str, Framework] = {
    # A router that hands the conversation to its sub-agents, served as its
    # own agent: `native/test_agent_transfer.py`. Who answers the next
    # message is ADK's Runner's to pick, which the server runs the agent
    # through.
    "adk": Framework(
        name="adk",
        agent_package="tests.scenarios.agents.adk_transfer",
        agent_entry="agent.py:create_agent",
        sdk_extras=("adk-server",),
    ),
}


APP_AGENTS: dict[str, Framework] = {
    # An ADK App with a plugin, beside its agent in one module, served by a
    # path that names neither: `native/test_app.py`. The server takes the
    # App, as ADK's loader does, and runs the agent with its plugins.
    "adk": Framework(
        name="adk",
        agent_package="tests.scenarios.agents.adk_app",
        agent_entry="agent.py",
        sdk_extras=("adk-server",),
    ),
}


WORKFLOW_AGENTS: dict[str, Framework] = {
    # An ADK Workflow that routes each message to a branch, beside one of
    # its agent nodes in one module, served by a path that names neither:
    # `native/test_workflow.py`. Its result, its questions and its agent
    # nodes reach the client as an agent's do.
    "adk": Framework(
        name="adk",
        agent_package="tests.scenarios.agents.adk_workflow",
        agent_entry="agent.py",
        sdk_extras=("adk-server",),
    ),
}


ENTRYPOINT_AGENTS: dict[str, Framework] = {
    # A LangGraph Functional API agent - an ``@entrypoint`` with a ``@task``
    # - served as its own agent: `native/test_entrypoint.py`. What the
    # entrypoint returns is the turn's answer, as a workflow's output is.
    "langgraph": Framework(
        name="langgraph",
        agent_package="tests.scenarios.agents.langgraph_entrypoint",
        agent_entry="agent.py:support",
        sdk_extras=("langgraph-server",),
    ),
}


NATIVE_UNSUPPORTED: dict[tuple[str, str], str] = {
    # (framework name, capability) -> why the framework has no such thing.
    #
    # UNSUPPORTED for the native scenarios, which drive a framework's own
    # features rather than commands: a scenario names the feature with
    # @pytest.mark.capability(key) and skips on the framework listed here.
    ("langgraph", "credential-request"): (
        "LangGraph has no credential request of its own; a graph would ask through interrupt()"
    ),
    ("langgraph", "long-running-tool"): (
        "LangGraph has no long-running tool; a tool waits for the user through interrupt(), which `confirm` drives"
    ),
    ("langgraph", "tool-confirmation"): (
        "LangGraph has no tool confirmation of its own; a graph asks through interrupt() and reads the answer itself"
    ),
    ("langgraph", "artifact-service"): (
        "LangGraph has no artifact service; a graph emits artifacts through the Aion API"
    ),
    ("langgraph", "tool-media"): (
        "LangGraph has no function response media; a tool's image is a block of its ToolMessage"
    ),
    ("adk", "prebuilt-agent"): (
        "ADK's LlmAgent is already its one standard way to build an agent; the "
        "rest of the native group runs it"
    ),
    ("adk", "subgraph"): (
        "ADK has no graphs inside graphs; it composes agents as sub_agents, which is "
        "a feature of its own"
    ),
    ("langgraph", "agent-sequence"): (
        "LangGraph has no workflow agent; a graph's edges are its sequence, and an "
        "interrupt between its nodes is `core/test_interrupts`"
    ),
    ("langgraph", "agent-loop"): (
        "LangGraph has no loop agent; a graph loops with an edge back to an earlier node"
    ),
    ("langgraph", "agent-transfer"): (
        "LangGraph has no transfer between agents of its own; a graph routes with its "
        "edges and keeps who is active in its state"
    ),
    ("langgraph", "error-response"): (
        "a LangChain chat model has no error response; it reports a failed call by "
        "raising, which `fail-after` drives"
    ),
    ("langgraph", "session-state"): (
        "LangGraph has no output_key or tool-written session state; its state is the "
        "graph's own channels"
    ),
    ("adk", "store"): (
        "ADK has no LangGraph store; its memory across conversations is the memory "
        "service, which the `memory-service` scenarios drive"
    ),
    ("langgraph", "app"): (
        "LangGraph has no App that holds a graph with plugins; a graph is compiled "
        "with what it runs with"
    ),
    ("langgraph", "workflow"): (
        "LangGraph has no ADK Workflow; a LangGraph graph is a workflow of its own, "
        "which every other scenario serves"
    ),
    ("adk", "entrypoint"): (
        "ADK has no Functional API; the agent that ends with a value of its own is "
        "a Workflow, which the `workflow` scenarios drive"
    ),
    ("langgraph", "memory-service"): (
        "LangGraph has no memory service; its memory across conversations is the store, "
        "which the `store` scenarios drive"
    ),
}


def native_unsupported_reason(framework: str, capability: str) -> str | None:
    """Why this framework's native agent cannot do that, or None."""
    return NATIVE_UNSUPPORTED.get((framework, capability))


@dataclass(frozen=True)
class Since:
    """The release a framework gained a feature in.

    Attributes:
        distribution: The framework's distribution, as installed.
        version: The first release that has the feature.
        reason: What a release before it does instead.
    """

    distribution: str
    version: str
    reason: str


NATIVE_SINCE: dict[tuple[str, str], Since] = {
    # (framework name, capability) -> the release the feature arrived in.
    #
    # The SDK supports every release in its range, so a feature a framework
    # gained inside the range is missing from the older releases. A native
    # scenario driving one runs where the server's installation has that
    # release or a newer one, and skips below it: on the oldest releases
    # allowed, for one, which the scenarios run against in the floors CI job.
    ("adk", "workflow"): Since(
        distribution="google-adk",
        version="2.12.0",
        reason=(
            "ADK before 2.0 has no Workflow, and the server reads a workflow's output from "
            "events that name it, which 2.12 is the first release tested with"
        ),
    ),
    ("adk", "long-running-tool"): Since(
        distribution="google-adk",
        version="2.0.0",
        reason=(
            "ADK before 2.0 does not resume a run with the reply to a long-running call, "
            "so the server fails the task on the pause instead of asking"
        ),
    ),
    ("adk", "tool-media"): Since(
        distribution="google-adk",
        version="2.7.0",
        reason=(
            "ADK before 2.7 has no function response media: a Part a tool returns is a "
            "value of its function response"
        ),
    ),
}


def native_since(framework: str, capability: str) -> Since | None:
    """The release this framework gained that feature in, or None when every allowed one has it."""
    return NATIVE_SINCE.get((framework, capability))


UNSUPPORTED: dict[tuple[str, str], str] = {
    # (framework name, command key) -> why this pair is skipped.
    ("adk", "stream-marked"): (
        "ADK's Thread.reply streams text only, and text cannot say it is the last chunk: "
        "the section ends with the end mark"
    ),
}


def unsupported_reason(framework: str, command_key: str) -> str | None:
    """Why this framework does not implement this command, or None."""
    return UNSUPPORTED.get((framework, command_key))


DIVERGENCES: dict[tuple[str, str], str] = {
    # (framework name, divergence key) -> what this adapter does instead.
    #
    # Different from UNSUPPORTED: there the framework cannot do the thing at
    # all and the scenario is skipped. Here both adapters do it and they
    # disagree about the result, which is a defect in one of them. The
    # scenario states the guarantee and is expected to fail on the listed
    # adapter, strictly: the day the adapter starts holding it, this entry has
    # to go or the run fails.
    #
}


def divergence_reason(framework: str, divergence_key: str) -> str | None:
    """What this framework does instead of holding that guarantee, or None."""
    return DIVERGENCES.get((framework, divergence_key))


NO_EVENT_ROUTER: dict[str, str] = {
    # framework name -> why this adapter reports no router handler.
    #
    # The event itself reaches the agent on every framework, and that is the
    # guarantee the scenarios state for all of them. Which handler it reaches
    # is a property of one adapter's authoring surface, so a scenario about
    # the handler name skips here, with the reason, instead of asking which
    # framework it is running on.
    "adk": (
        "the ADK adapter has no event router; every turn reaches the agent the same "
        "way, whatever the event is"
    ),
}


def no_event_router_reason(framework: str) -> str | None:
    """Why this framework names no router handler, or None when it names one."""
    return NO_EVENT_ROUTER.get(framework)


def implemented_commands(framework: Framework) -> frozenset[str]:
    """Command keys this framework's agent has a behaviour for.

    Read from ``<agent_package>.behaviors.BEHAVIORS``, the table the agent
    dispatches on, so the answer is the one a running agent would give. The
    import is deferred: nothing here needs the framework installed until it
    is asked about.
    """
    module = importlib.import_module(f"{framework.agent_package}.behaviors")
    return frozenset(module.BEHAVIORS)
