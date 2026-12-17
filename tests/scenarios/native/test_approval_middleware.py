"""LangChain's ``HumanInTheLoopMiddleware`` on a prebuilt agent, answered through the server.

The middleware stops the agent before a tool call and asks with
``interrupt()`` for one decision per call. The server turns that request
into the task's question with a ``responseSchema`` of the decisions the tool
allows, refuses a reply that does not fit it, and hands a fitting one to the
middleware as it is: an approval runs the tool, a rejection does not.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio
from a2a.types import TaskState
from a2a.utils.errors import InvalidParamsError
from google.protobuf.json_format import MessageToDict

from tests.scenarios.agents.native_script import COUNT_TOOL, COUNTED_ANSWER
from tests.scenarios.conftest import serve_for
from tests.scenarios.frameworks import APPROVAL_AGENTS, Framework
from tests.scenarios.harness import DataAttachment, ScenarioClient, ServeVariant, final_task, section_texts

pytestmark = [pytest.mark.native, pytest.mark.capability("prebuilt-agent")]



@pytest_asyncio.fixture(loop_scope="session")
async def approval(framework: Framework):
    """A client on the prebuilt agent with the approval middleware, served for the session."""
    server = serve_for(APPROVAL_AGENTS[framework.name], ServeVariant())
    async with await ScenarioClient.connect(server.base_url, server.variant.agent_id) as client:
        yield client


async def _asked(client: ScenarioClient, calls: Path):
    """Ask the agent to call ``count_call``, which appends a line to ``calls`` each time it runs."""
    asked = final_task(await client.send(f"counted {calls}"))
    assert asked.state == "INPUT_REQUIRED"
    return asked


def _runs(calls: Path) -> int:
    return calls.read_text().count("call") if calls.exists() else 0


async def test_the_question_names_the_call_and_carries_the_schema_of_the_decisions(
    approval: ScenarioClient, tmp_path: Path
) -> None:
    asked = await _asked(approval, tmp_path / "calls")

    stored = await approval.get_task(asked.task_id)

    request = MessageToDict(stored.status.message.parts[-1].data)
    assert [action["name"] for action in request["action_requests"]] == [COUNT_TOOL]
    schema = MessageToDict(stored.status.message.metadata)["responseSchema"]
    assert "decisions" in schema["properties"]


async def test_a_reply_that_is_not_a_decision_is_refused_and_the_task_keeps_waiting(
    approval: ScenarioClient, tmp_path: Path
) -> None:
    calls = tmp_path / "calls"
    asked = await _asked(approval, calls)

    with pytest.raises(InvalidParamsError) as refused:
        await approval.send("yes", task_id=asked.task_id, context_id=asked.context_id)

    assert "does not match the question's responseSchema" in str(refused.value)
    assert (await approval.get_task(asked.task_id)).status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert _runs(calls) == 0


async def test_an_approval_runs_the_tool(approval: ScenarioClient, tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    asked = await _asked(approval, calls)

    events = await approval.send(
        "", task_id=asked.task_id, context_id=asked.context_id,
        data=[DataAttachment(data={"decisions": [{"type": "approve"}]})],
    )

    assert final_task(events).state == "COMPLETED"
    assert _runs(calls) == 1
    assert section_texts(events)[-1] == COUNTED_ANSWER


async def test_a_rejection_does_not_run_the_tool_and_the_agent_answers(approval: ScenarioClient, tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    asked = await _asked(approval, calls)

    events = await approval.send(
        "", task_id=asked.task_id, context_id=asked.context_id,
        data=[DataAttachment(data={"decisions": [{"type": "reject", "message": "not now"}]})],
    )

    assert final_task(events).state == "COMPLETED"
    assert _runs(calls) == 0
    assert section_texts(events)[-1] == COUNTED_ANSWER
