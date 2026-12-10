"""A ``LoopAgent`` that runs two steps twice; the first step asks the user before it answers.

A loop is a workflow agent of its own: ADK runs its sub-agents in order and
then starts them again, ``max_iterations`` times. A pause inside it has to
resume the loop - the step that asked answers, the rest of the round runs,
and the next round follows - as it does under ADK's own ``Runner``.

The first step asks in every round, as a confirmation tool does each time
it is called: the answer finishes the round, and the next round asks again.
"""

from __future__ import annotations

from google.adk.agents import LlmAgent, LoopAgent

from tests.scenarios.agents.adk_native.agent import confirm_action
from tests.scenarios.agents.adk_sequence.agent import STEPS, StepLlm, step_answer

__all__ = ["ROUNDS", "STEPS", "create_agent", "step_answer"]

AGENT_NAME = "loop_agent"
ROUNDS = 2
"""How many times the loop runs its steps."""


def create_agent() -> LoopAgent:
    """Build the loop: a step that asks, then a step that answers, ``ROUNDS`` times."""
    first, second = STEPS
    return LoopAgent(
        name=AGENT_NAME,
        max_iterations=ROUNDS,
        sub_agents=[
            LlmAgent(name=first, model=StepLlm(step=first, asks=True), tools=[confirm_action]),
            LlmAgent(name=second, model=StepLlm(step=second)),
        ],
    )
