"""Server-wide URL path constants, the agent's proxy path and default protocol version."""

from aion.core.agent_path import AGENT_PROXY_PREFIX, build_agent_path

__all__ = [
    "A2A_VERSION_DEFAULT",
    "AGENT_PROXY_PREFIX",
    "CONFIGURATION_FILE_URL",
    "HEALTH_CHECK_URL",
    "build_agent_path",
]

HEALTH_CHECK_URL = "/health/"
CONFIGURATION_FILE_URL = "/.well-known/configuration.json"
A2A_VERSION_DEFAULT = "1.0"
