"""URL patterns and path constants of the proxy, with the agent path builder it shares with the server."""

import re

from aion.core.agent_path import AGENT_PROXY_PREFIX, build_agent_path

__all__ = [
    "AGENT_PATH_PATTERN",
    "AGENT_PROXY_PREFIX",
    "AGENT_PROXY_URL",
    "HEALTH_CHECK_URL",
    "MANIFEST_URL",
    "SYSTEM_HEALTH_CHECK_URL",
    "build_agent_path",
]

HEALTH_CHECK_URL = "/health/"
SYSTEM_HEALTH_CHECK_URL = "/health/system/"
MANIFEST_URL = "/.well-known/manifest.json"

AGENT_PROXY_URL = f"{AGENT_PROXY_PREFIX}/{{path:path}}"

# Matches both forms an agent's root can be written in, since both are routed.
# Group 2 is None for a bare root - use ``or ''``.
AGENT_PATH_PATTERN = re.compile(r'^/agents/([^/]+)(?:/(.*))?$')
