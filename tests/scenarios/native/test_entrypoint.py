"""A LangGraph Functional API agent: the value its ``@entrypoint`` returns is the answer.

The server reads that value as it reads an ADK workflow's output: text is
the reply, a dict that is not the graph's state or any other value the
``structured_response`` artifact, and None adds nothing. A reply a model
streamed inside a ``@task`` reaches the client once, as the stream, and the
task's history keeps the text the entrypoint returned.
"""

from __future__ import annotations

import pytest
import pytest_asyncio

from tests.scenarios.agents.langgraph_entrypoint import agent
from tests.scenarios.conftest import serve_for
from tests.scenarios.frameworks import ENTRYPOINT_AGENTS, Framework
from tests.scenarios.harness import (
    ASSISTANT_ANSWER_ARTIFACT_ID,
    ScenarioClient,
    ServeVariant,
    artifact_updates,
    data_of_parts,
    final_task,
    reply_texts,
    section_texts,
)

pytestmark = [pytest.mark.native, pytest.mark.capability("entrypoint")]


@pytest_asyncio.fixture(loop_scope="session")
async def functional(framework: Framework):
    """A client on the framework's Functional API agent, served for the session."""
    server = serve_for(ENTRYPOINT_AGENTS[framework.name], ServeVariant())
    async with await ScenarioClient.connect(server.base_url, server.variant.agent_id) as client:
        yield client


def _history_texts(task) -> list[str]:
    return [part.text for message in task.history for part in message.parts if part.text]


async def test_returned_text_is_the_reply(functional: ScenarioClient) -> None:
    events = await functional.send("text hello world")

    assert reply_texts(events) == [agent.echo("hello world")]
    assert [update.text for update in artifact_updates(events, ASSISTANT_ANSWER_ARTIFACT_ID)] == [
        agent.echo("hello world")
    ]
    assert final_task(events).state == "COMPLETED"


async def test_the_value_of_entrypoint_final_is_the_reply(functional: ScenarioClient) -> None:
    events = await functional.send("final hello")

    assert reply_texts(events) == [agent.final("hello")]


async def test_any_other_value_is_the_structured_response(functional: ScenarioClient) -> None:
    events = await functional.send("data hello world")

    stored = await functional.get_task(final_task(events).task_id)
    structured = [
        value for artifact in stored.artifacts if artifact.name == "structured_response"
        for value in data_of_parts(artifact.parts)
    ]
    assert structured == [agent.words("hello world")]
    assert reply_texts(events) == []


async def test_none_completes_without_an_answer(functional: ScenarioClient) -> None:
    events = await functional.send("quiet")

    assert reply_texts(events) == []
    assert artifact_updates(events, ASSISTANT_ANSWER_ARTIFACT_ID) == []
    assert final_task(events).state == "COMPLETED"


async def test_a_reply_streamed_in_a_task_is_sent_once_and_kept_in_the_history(functional: ScenarioClient) -> None:
    events = await functional.send("say alpha beta gamma")

    assert section_texts(events) == ["alpha beta gamma"]
    assert reply_texts(events) == []
    stored = await functional.get_task(final_task(events).task_id)
    assert _history_texts(stored) == ["say alpha beta gamma", "alpha beta gamma"]
