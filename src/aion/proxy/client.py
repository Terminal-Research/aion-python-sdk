"""

HTTP client management for AION Agent Proxy Server
"""
import logging
from contextlib import asynccontextmanager
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

class ProxyHttpClient:
    """Manages HTTP client lifecycle for proxy server"""

    def __init__(self):
        self.client: Optional[httpx.AsyncClient] = None

    @asynccontextmanager
    async def lifespan(self):
        """
        Context manager for HTTP client lifecycle

        Yields:
            httpx.AsyncClient: The initialized HTTP client
        """
        # Startup
        # No limit on connections to the agents: every open stream and every
        # request waiting for its answer holds one, and a shared limit would
        # let the streams of one agent keep requests to every other agent
        # waiting. How much load an agent takes is the agent server's to say.
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=20),
        )
        logger.debug("HTTP client initialized")

        try:
            yield self.client
        finally:
            # Shutdown
            if self.client:
                await self.client.aclose()
                logger.debug("HTTP client closed")

    def get_client(self) -> httpx.AsyncClient:
        """
        Get the current HTTP client instance

        Returns:
            httpx.AsyncClient: The HTTP client

        Raises:
            RuntimeError: If client is not initialized
        """
        if self.client is None:
            raise RuntimeError("HTTP client not initialized")
        return self.client
