"""The Context extension on a real deployment: discover it, list and read contexts, delete one.

A direct client - the kind that talks to ``aion serve`` without the Aion
control plane - finds the extension on the agent card and uses its three
methods over JSON-RPC and over HTTP+JSON through the proxy:

* a conversation the caller had is listed and read back, its turns in order,
  with every artifact of the tasks on the page of history it reads;
* another caller neither sees it nor can delete it;
* deleting it cancels the turn still running in it, and afterwards nothing of
  it is listed, read or continued: the same context ID starts a conversation
  with no memory of the old one.
"""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest

from tests.scenarios.commands import echo_text, stream_text, think_text, thoughts_texts
from tests.scenarios.frameworks import Framework
from tests.scenarios.harness import (
    ASSISTANT_ANSWER_ARTIFACT_ID,
    STREAM_DELTA_ARTIFACT_ID,
    THINKING_DELTA_ARTIFACT_ID,
    ScenarioClient,
    ServeProcess,
    final_task,
    session_subject,
)
from tests.scenarios.harness.recorder import _payload_of, to_event

pytestmark = [pytest.mark.contexts]

CONTEXT_EXTENSION_URI = "https://docs.aion.to/a2a/extensions/aion/context/1.0.0"
"""The unified Context extension, written out: the harness imports nothing from ``aion``."""

CONTEXT_NOT_FOUND = 1000
MISSING_AUTHENTICATION = -32051
TASK_NOT_FOUND = -32001


async def _other_caller(server: ServeProcess) -> ScenarioClient:
    return await ScenarioClient.connect(
        server.base_url, server.variant.agent_id, subject=session_subject(str(uuid.uuid4()))
    )


async def _context_ids(client: ScenarioClient) -> list[str]:
    response = await client.rpc("GetContexts", {"historyLength": 100})
    return [entry["contextId"] for entry in response["result"]]


def _artifacts(view: dict) -> dict[tuple[str, str], list[str]]:
    """The artifacts of a GetContext result: (task id, artifact id) to the text of each part."""
    return {
        (task["id"], entry["artifactId"]): [part["text"] for part in entry.get("parts", []) if "text" in part]
        for task in view["tasks"] for entry in task.get("artifacts", [])
    }


async def test_the_card_declares_the_context_extension(client: ScenarioClient) -> None:
    """Declared once and optional: its methods need no activation."""
    declared = [ext for ext in client.card.capabilities.extensions if ext.uri == CONTEXT_EXTENSION_URI]

    assert len(declared) == 1
    assert not declared[0].required


async def test_a_call_without_a_token_is_refused_in_each_bindings_format(server: ServeProcess) -> None:
    """``401`` on both bindings: a JSON-RPC error with ``-32051``, and a problem detail over HTTP+JSON."""
    async with httpx.AsyncClient(timeout=10.0) as anonymous:
        rpc = await anonymous.post(
            server.agent_url(),
            json={"jsonrpc": "2.0", "id": "1", "method": "GetContexts", "params": {}},
            headers={"A2A-Version": "1.0"},
        )
        http = await anonymous.post(f"{server.agent_url().rstrip('/')}/context:get", json={"contextId": "c-1"})

    assert rpc.status_code == 401
    assert rpc.headers["www-authenticate"].startswith("Bearer")
    assert rpc.json()["id"] is None
    assert rpc.json()["error"]["code"] == MISSING_AUTHENTICATION

    assert http.status_code == 401
    assert http.headers["www-authenticate"].startswith("Bearer")
    assert http.headers["content-type"] == "application/problem+json"
    assert (http.json()["title"], http.json()["status"]) == ("Unauthorized", 401)


@pytest.mark.command("echo")
async def test_a_conversation_is_listed_and_read_back(server: ServeProcess) -> None:
    """A caller's conversation is listed and read back in order, over JSON-RPC and HTTP+JSON."""
    context_id = str(uuid.uuid4())
    async with await _other_caller(server) as client:
        final_task(await client.send("echo first", context_id=context_id))
        final_task(await client.send("echo second", context_id=context_id))

        assert context_id in await _context_ids(client)
        view = (await client.rpc("GetContext", {"contextId": context_id}))["result"]
        texts = [part["text"] for task in view["tasks"] for message in task["history"] for part in message["parts"] if "text" in part]
        assert texts == ["echo first", echo_text("first"), "echo second", echo_text("second")]
        assert view["tasks"][-1]["status"]["state"] == "TASK_STATE_COMPLETED"
        assert view["lastActivityAt"].endswith("Z")

        newest = (await client.rpc("GetContext", {"contextId": context_id, "pageSize": 1}))["result"]
        assert newest["tasks"] == view["tasks"][-1:]

        # The same answers over HTTP+JSON, through the proxy.
        over_http = await client._http.post(f"{client.agent_url}/context:get", json={"contextId": context_id})
        assert over_http.status_code == 200
        assert over_http.json()["tasks"] == view["tasks"]


@pytest.mark.command("think")
async def test_a_context_returns_every_artifact_of_the_tasks_on_its_page(server: ServeProcess, framework: Framework) -> None:
    """Each selected task carries its own artifacts, including answers and thoughts.

    The first turn streams its answer. The second thinks and replies. A one-task page contains the
    second turn's, and so are the artifacts that come with it.
    """
    context_id = str(uuid.uuid4())
    async with await _other_caller(server) as client:
        streamed = final_task(await client.send("stream 3", context_id=context_id))
        thought = final_task(await client.send("think 2", context_id=context_id))

        view = (await client.rpc("GetContext", {"includeArtifacts": True, "contextId": context_id}))["result"]
        first_turn = ["stream 3", stream_text(3)]
        assert [part["text"] for task in view["tasks"] for msg in task["history"] for part in msg["parts"] if "text" in part] == [
            *first_turn, "think 2", think_text(),
        ]
        assert _artifacts(view) == {
            (streamed.task_id, STREAM_DELTA_ARTIFACT_ID): [stream_text(3)],
            (thought.task_id, THINKING_DELTA_ARTIFACT_ID): list(thoughts_texts(2)),
            (thought.task_id, ASSISTANT_ANSWER_ARTIFACT_ID): [think_text()],
        }

        newest = (await client.rpc("GetContext", {"includeArtifacts": True, "contextId": context_id, "pageSize": 1}))["result"]
        assert [part["text"] for task in newest["tasks"] for message in task["history"] for part in message["parts"]] == [
            "think 2",
            think_text(),
        ]
        assert set(_artifacts(newest)) == {
            (thought.task_id, THINKING_DELTA_ARTIFACT_ID),
            (thought.task_id, ASSISTANT_ANSWER_ARTIFACT_ID),
        }


@pytest.mark.command("echo")
async def test_another_caller_neither_sees_nor_deletes_it(server: ServeProcess) -> None:
    """Knowing a context ID lets another caller neither read nor delete the context."""
    context_id = str(uuid.uuid4())
    async with await _other_caller(server) as owner, await _other_caller(server) as stranger:
        final_task(await owner.send("echo mine", context_id=context_id))

        assert context_id not in await _context_ids(stranger)
        read = await stranger.rpc("GetContext", {"contextId": context_id})
        assert read["error"]["code"] == CONTEXT_NOT_FOUND
        assert (await stranger.rpc("DeleteContext", {"contextId": context_id}))["result"] == {
            "contextId": context_id
        }

        assert context_id in await _context_ids(owner)


@pytest.mark.command("slow")
async def test_deleting_a_context_cancels_its_running_turn_and_forgets_it(server: ServeProcess) -> None:
    """Deleting a context cancels its running turn; the ID then starts a conversation with no memory."""
    context_id = str(uuid.uuid4())
    async with await _other_caller(server) as client:
        final_task(await client.send("echo before", context_id=context_id))

        task_id = None
        stream = client.stream("slow 30", context_id=context_id)
        async for response in stream:
            event = to_event(_payload_of(response))
            task_id = task_id or event.task_id
            if event.state == "WORKING" and task_id:
                break
        assert task_id is not None

        deleted = await asyncio.wait_for(client.rpc("DeleteContext", {"contextId": context_id}), timeout=60)
        assert deleted["result"] == {"contextId": context_id}, deleted
        # The running turn's own stream ends: it was cancelled, not left behind.
        rest = [to_event(_payload_of(response)) async for response in stream]
        assert rest and rest[-1].state == "CANCELED"

        assert context_id not in await _context_ids(client)
        assert (await client.rpc("GetContext", {"contextId": context_id}))["error"]["code"] == CONTEXT_NOT_FOUND
        assert (await client.rpc("GetTask", {"id": task_id}))["error"]["code"] == TASK_NOT_FOUND

        # The ID is free again, and what follows remembers nothing before it.
        final_task(await client.send("echo after", context_id=context_id))
        view = (await client.rpc("GetContext", {"contextId": context_id}))["result"]
        texts = [part["text"] for task in view["tasks"] for message in task["history"] for part in message["parts"] if "text" in part]
        assert texts == ["echo after", echo_text("after")]
