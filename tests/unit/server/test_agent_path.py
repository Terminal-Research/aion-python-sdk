"""The agent's path behind the proxy, as the card, the proxy and the CLI all build it."""

import pytest

from aion.server.constants import AGENT_PROXY_PREFIX, build_agent_path


@pytest.mark.parametrize(("agent_id", "expected"), [
    ("support-bot", "/agents/support-bot"),
    ("support_bot", "/agents/support_bot"),
    ("Sales Agent", "/agents/Sales%20Agent"),
    ("a/b", "/agents/a%2Fb"),
    ("агент", "/agents/%D0%B0%D0%B3%D0%B5%D0%BD%D1%82"),
])
def test_the_agent_id_is_one_encoded_path_segment(agent_id, expected):
    """An id of any form gives a valid address, and ids that differ give different ones."""
    assert build_agent_path(agent_id) == expected


def test_a_sub_path_is_appended_after_the_encoded_id():
    """The sub-path is the caller's own path and is not encoded again."""
    assert build_agent_path("Sales Agent", ".well-known/agent-card.json") == (
        "/agents/Sales%20Agent/.well-known/agent-card.json"
    )


def test_the_proxy_routes_and_the_server_share_one_definition():
    """The proxy derives its routes from the prefix the agent advertises."""
    from aion.proxy import constants as proxy_constants

    assert proxy_constants.AGENT_PROXY_PREFIX is AGENT_PROXY_PREFIX
    assert proxy_constants.build_agent_path is build_agent_path
