"""Server-wide URL path constants, the agent's proxy path and default protocol version."""

from urllib.parse import quote

HEALTH_CHECK_URL = "/health/"
CONFIGURATION_FILE_URL = "/.well-known/configuration.json"
A2A_VERSION_DEFAULT = "1.0"

# The one place the shape of an agent's address behind the proxy is written down.
# The proxy derives its routes from it, and build_agent_path is the only supported
# way to produce an address: an address spelled by hand in a second place drifts
# from this one silently, because a caller that guesses wrong is redirected rather
# than refused. It lives in the server rather than the proxy because the agent
# itself advertises this address in its card.
AGENT_PROXY_PREFIX = "/agents/{agent_id}"


def build_agent_path(agent_id: str, path: str = "") -> str:
    """Build the path of an agent, or of one of its endpoints, behind the proxy.

    The agent id is percent-encoded as one path segment, so an id of any form
    gives a valid address: ``Sales Agent`` becomes ``/agents/Sales%20Agent``,
    which the proxy's routes decode back to the id.

    The root form carries no trailing slash. That is what an OpenAPI ``servers``
    entry needs - Swagger UI appends operation paths that already start with a
    slash - and it is a valid address in its own right, routed directly rather
    than through a redirect.

    Args:
        agent_id: The agent identifier.
        path: Optional sub-path (e.g., 'docs', 'openapi.json'). Leading slashes
            are stripped so callers can pass either spelling.

    Returns:
        Full agent proxy path (e.g., '/agents/my-agent/docs').
    """
    base = AGENT_PROXY_PREFIX.format(agent_id=quote(agent_id, safe=""))
    clean_path = path.lstrip("/")
    return f"{base}/{clean_path}" if clean_path else base
