"""The answer an agent keeps after its model, through `aion serve`.

An agent's own step after the model - an ADK ``after_model_callback``, a
LangGraph node after the model call, as an ``after_model`` middleware is -
may change the whole answer once the model has streamed it: a PII filter
masks it, say. The native agents do that for ``mask``: every digit of the
whole answer is masked, and the chunks the model streamed keep them.

What the client is owed:

* on a deployment that streams, the chunks went out as the model streamed
  them. A LangGraph task keeps them in ``aion:stream-delta`` and holds the
  text the graph keeps in its history. ADK sends the text its callback keeps
  after the chunks as a section of its own, which starts the artifact over;
* an agent whose ``capabilities.streaming`` is false says so on its card and
  refuses ``SendStreamingMessage``; its model answers whole, and the native
  agents mask the answer in the step that returns it, so the text the model
  produced before that step reaches neither the client nor the task.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from a2a.utils.errors import UnsupportedOperationError

from tests.scenarios.agents.native_script import masked, tokens
from tests.scenarios.conftest import serve_for
from tests.scenarios.frameworks import Framework
from tests.scenarios.harness import (
    STREAM_DELTA_ARTIFACT_ID,
    ScenarioClient,
    ServeVariant,
    final_task,
    is_chunk,
    reply_texts,
    section_texts,
    stored_artifact,
)
from tests.scenarios.harness.recorder import stored_messages

pytestmark = pytest.mark.native

NO_STREAMING = ServeVariant(name="no-streaming")
ANSWER = "Call 555 0100 today"


@pytest_asyncio.fixture(loop_scope="session")
async def whole_client(framework: Framework):
    """A client on the native agent of a deployment where it does not stream its answer."""
    server = serve_for(framework, NO_STREAMING)
    async with await ScenarioClient.connect(server.base_url, server.variant.agent_id) as client:
        yield client


def _texts_of(task) -> list[str]:
    """Every text the stored task holds: its messages' and its artifacts'."""
    texts = [part.text for message in stored_messages(task) for part in message.parts if part.text]
    return texts + [part.text for artifact in task.artifacts for part in artifact.parts if part.text]


async def test_the_answer_the_agent_keeps_after_the_model_streamed(client: ScenarioClient, framework: Framework) -> None:
    events = await client.send(f"mask {ANSWER}")

    chunks = [event for event in events if is_chunk(event)]
    assert chunks[0].text == tokens(ANSWER)[0]
    assert reply_texts(events) == []
    closing = final_task(events)
    assert closing.state == "COMPLETED"
    stored = await client.get_task(closing.task_id)
    answer = stored_artifact(stored, STREAM_DELTA_ARTIFACT_ID)
    replies = [part.text for message in stored_messages(stored) for part in message.parts if part.text]
    if framework.commits_streamed_reply:
        assert section_texts(events)[-1] == ANSWER
        assert answer is not None and [part.text for part in answer.parts] == [ANSWER]
        assert replies == [f"mask {ANSWER}", masked(ANSWER)]
    else:
        assert (chunks[-1].text, chunks[-1].append, chunks[-1].last_chunk) == (masked(ANSWER), False, True)
        assert section_texts(events)[-1] == masked(ANSWER)
        assert answer is not None and [part.text for part in answer.parts] == [masked(ANSWER)]
        assert replies == [f"mask {ANSWER}"]


@pytest.mark.variant("no-streaming")
async def test_an_agent_that_does_not_stream_says_so_on_its_card(whole_client: ScenarioClient) -> None:
    assert whole_client.card.capabilities.streaming is False
    assert whole_client.card.capabilities.push_notifications is True


@pytest.mark.variant("no-streaming")
async def test_an_agent_that_does_not_stream_refuses_a_streaming_request(framework: Framework) -> None:
    """A client that does not read the card asks for a stream anyway, and is refused in the stream it opened."""
    server = serve_for(framework, NO_STREAMING)
    async with await ScenarioClient.connect(server.base_url, server.variant.agent_id) as client:
        client.card.capabilities.streaming = True
        with pytest.raises(UnsupportedOperationError, match="Streaming is not supported"):
            await client.send("say hello")


@pytest.mark.variant("no-streaming")
async def test_an_agent_that_does_not_stream_answers_whole(whole_client: ScenarioClient) -> None:
    events = await whole_client.send("say the quick brown fox")

    closing = final_task(events)
    assert closing.state == "COMPLETED"
    stored = await whole_client.get_task(closing.task_id)
    assert "the quick brown fox" in _texts_of(stored)
    assert not any(text in _texts_of(stored) for text in tokens("the quick brown fox")[:-1])


@pytest.mark.variant("no-streaming")
async def test_an_agent_that_does_not_stream_keeps_only_the_answer_after_its_model(whole_client: ScenarioClient) -> None:
    events = await whole_client.send(f"mask {ANSWER}")

    closing = final_task(events)
    assert closing.state == "COMPLETED"
    stored = await whole_client.get_task(closing.task_id)
    texts = _texts_of(stored)
    assert masked(ANSWER) in texts
    assert not any(digit in text for text in texts if text != f"mask {ANSWER}" for digit in "0123456789")
