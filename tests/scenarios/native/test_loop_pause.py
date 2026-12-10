"""A pause inside a loop of agents.

An ADK ``LoopAgent`` runs its sub-agents in order and then starts them again,
``max_iterations`` times. When a step asks the user, the run pauses and the
task waits for input. The answer has to resume the loop, not only the step
that asked: that step finishes, the rest of the round runs, and so do the
rounds after it, as under ADK's own ``Runner``.
"""

from __future__ import annotations

import pytest
import pytest_asyncio

from tests.scenarios.agents.adk_loop.agent import ROUNDS, STEPS, step_answer
from tests.scenarios.conftest import serve_for
from tests.scenarios.frameworks import LOOP_AGENTS, Framework
from tests.scenarios.harness import ScenarioClient, ServeVariant, final_task, reply_texts

pytestmark = [pytest.mark.native, pytest.mark.capability("agent-loop")]


@pytest_asyncio.fixture(loop_scope="session")
async def loop(framework: Framework):
    """A client on the framework's loop of agents, served for the session."""
    server = serve_for(LOOP_AGENTS[framework.name], ServeVariant())
    async with await ScenarioClient.connect(server.base_url, server.variant.agent_id) as client:
        yield client


async def test_a_step_asking_in_the_first_round_pauses_the_task(loop: ScenarioClient) -> None:
    opened = final_task(await loop.send("go"))

    assert opened.state == "INPUT_REQUIRED"
    assert opened.text == f"Proceed with {STEPS[0]}?"


async def test_the_answer_finishes_the_round_and_the_next_round_asks_again(loop: ScenarioClient) -> None:
    """The step that asked finishes with the answer, the round goes on, and the next round's first step asks."""
    opened = final_task(await loop.send("go"))

    events = await loop.send("yes", task_id=opened.task_id, context_id=opened.context_id)

    first, second = STEPS
    assert reply_texts(events) == [step_answer(first, "yes"), step_answer(second)]
    asked = final_task(events)
    assert asked.state == "INPUT_REQUIRED"
    assert asked.text == f"Proceed with {first}?"


async def test_answering_every_round_runs_the_loop_to_its_end(loop: ScenarioClient) -> None:
    """Each answer resumes the loop where it stopped, until it has run ``max_iterations`` rounds."""
    first, second = STEPS
    task = final_task(await loop.send("go"))
    replies: list[str] = []
    for _ in range(ROUNDS):
        assert task.state == "INPUT_REQUIRED"
        events = await loop.send("yes", task_id=task.task_id, context_id=task.context_id)
        replies += reply_texts(events)
        task = final_task(events)

    assert replies == [step_answer(first, "yes"), step_answer(second)] * ROUNDS
    assert task.state == "COMPLETED"


async def test_the_next_turn_starts_the_loop_from_its_first_round(loop: ScenarioClient) -> None:
    """After the loop ran out its rounds, a new message starts it again, and its first step asks again."""
    task = final_task(await loop.send("go"))
    for _ in range(ROUNDS):
        task = final_task(await loop.send("yes", task_id=task.task_id, context_id=task.context_id))

    again = final_task(await loop.send("go again", context_id=task.context_id))

    assert again.state == "INPUT_REQUIRED"
