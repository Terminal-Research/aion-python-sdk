"""Behind the proxy at AION_PUBLIC_URL, the card leads a2a-sdk's client to the agent."""

from __future__ import annotations

import uuid

import httpx
import pytest
import pytest_asyncio
from a2a.client import ClientConfig, ClientFactory
from a2a.client.card_resolver import parse_agent_card
from a2a.types.a2a_pb2 import Message, Part, Role, SendMessageRequest, TaskState

from aion.server.constants import build_agent_path
from aion.server.settings import app_settings
from tests.support.agent_app import agent_app, proxied, user_token

pytestmark = [pytest.mark.asyncio(loop_scope="module")]

PUBLIC_URL = "https://agents.example.com"
AGENT_ID = "Sales Agent"
AGENT_URL = "https://agents.example.com/agents/Sales%20Agent"
CARD_PATH = ".well-known/agent-card.json"


@pytest_asyncio.fixture(loop_scope="module")
async def through_proxy(monkeypatch):
    """An agent whose id needs encoding, served behind the proxy at ``PUBLIC_URL``."""
    monkeypatch.delenv("DEPLOYMENT_ID", raising=False)
    monkeypatch.setattr(app_settings, "public_url", PUBLIC_URL)
    async with agent_app(agent_id=AGENT_ID) as served, proxied(served) as behind_proxy:
        yield behind_proxy


async def test_both_interfaces_give_the_agent_address_behind_the_public_proxy(through_proxy) -> None:
    response = await through_proxy.client.get(build_agent_path(AGENT_ID, CARD_PATH))

    assert response.status_code == 200
    assert [
        (interface["url"], interface["protocolVersion"])
        for interface in response.json()["supportedInterfaces"]
    ] == [(AGENT_URL, "1.0"), (AGENT_URL, "0.3")]


async def test_the_v03_card_gives_the_same_address(through_proxy) -> None:
    response = await through_proxy.client.get(build_agent_path(AGENT_ID, CARD_PATH), headers={"A2A-Version": "0.3"})

    assert response.json()["url"] == AGENT_URL


async def test_a_client_built_from_the_card_reaches_the_agent_through_the_proxy(through_proxy) -> None:
    card = parse_agent_card((await through_proxy.client.get(build_agent_path(AGENT_ID, CARD_PATH))).json())
    sent: list[str] = []

    async def record(request: httpx.Request) -> None:
        sent.append(str(request.url))

    http = httpx.AsyncClient(
        transport=through_proxy.client._transport,
        headers={"Authorization": f"Bearer {user_token()}"},
        event_hooks={"request": [record]},
    )
    client = ClientFactory(ClientConfig(streaming=False, httpx_client=http)).create(card)
    try:
        request = SendMessageRequest(
            message=Message(message_id=uuid.uuid4().hex, role=Role.ROLE_USER, parts=[Part(text="hello")])
        )
        events = [event async for event in client.send_message(request)]
    finally:
        await http.aclose()

    assert sent == [AGENT_URL]
    assert events[-1].task.status.state == TaskState.TASK_STATE_COMPLETED
    assert [part.text for part in events[-1].task.status.message.parts] == ["echo: hello"]
