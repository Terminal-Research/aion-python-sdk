"""Request handlers for the AION Agent Proxy Server."""

import asyncio
import logging
from typing import Any, AsyncIterator, Dict
from urllib.parse import quote

import httpx
from fastapi import Request, Response
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from .exceptions import (
    AgentNotFoundException,
    AgentUnavailableException,
    AgentTimeoutException,
    AgentProxyException
)
from .types import AgentHealthInfo

logger = logging.getLogger(__name__)

# Upstream timeout for forwarded requests: connect/write/pool stay bounded,
# but read is unbounded - streamed agent responses (SSE task updates) may
# legitimately stay silent between chunks longer than any fixed limit.
_FORWARD_TIMEOUT = httpx.Timeout(30.0, read=None)

# Headers that describe the *client's* connection to the proxy and say nothing
# about the proxy's own connection upstream. `host` would address the wrong
# server; the framing headers (RFC 9110 7.6.1) describe a hop that ends here -
# forwarding `content-length` or `transfer-encoding` alongside a body httpx
# re-frames itself is how a request ends up declaring two different lengths.
_REQUEST_HEADERS_MANAGED_BY_PROXY = frozenset({
    'host',
    'connection',
    'content-length',
    'keep-alive',
    'proxy-authenticate',
    'proxy-authorization',
    'te',
    'trailer',
    'transfer-encoding',
    'upgrade',
})

_RESPONSE_HEADERS_MANAGED_BY_PROXY = frozenset({
    'connection',
    'content-length',
    'date',
    'keep-alive',
    'proxy-authenticate',
    'proxy-authorization',
    'server',
    'te',
    'trailer',
    'transfer-encoding',
    'upgrade',
})


class UpstreamStreamingResponse(StreamingResponse):
    """Stream one HTTPX response and always release its connection.

    Starlette normally runs response background tasks after streaming. A
    downstream disconnect can instead raise before those tasks run, so this
    response closes the upstream connection from a ``finally`` block.
    """

    def __init__(
        self,
        upstream_response: httpx.Response,
        headers: Dict[str, str],
        agent_id: str,
    ) -> None:
        """Initialize a response backed by the upstream raw byte stream.

        Args:
            upstream_response: Open HTTPX response to forward.
            headers: End-to-end response headers safe to forward downstream.
            agent_id: Target agent identifier, used when logging stream errors.
        """
        self._upstream_response = upstream_response
        self._agent_id = agent_id
        super().__init__(
            content=self._relay_upstream(),
            status_code=upstream_response.status_code,
            headers=headers,
        )
        # A cookie expiry may contain a comma. Preserve separate setters
        # through the local proxy, including on redirects.
        if "set-cookie" in headers:
            del self.headers["set-cookie"]
            for cookie in upstream_response.headers.get_list("set-cookie"):
                self.headers.append("set-cookie", cookie)

    async def _relay_upstream(self) -> AsyncIterator[bytes]:
        """Yield upstream body bytes, ending the body on a transport failure.

        ``aiter_raw`` skips HTTPX content decoding, so the forwarded bytes stay
        consistent with the upstream headers - including ``content-encoding``.
        After headers are sent, propagating a read failure interrupts the
        downstream body. A normal end would report a partial download as complete.

        Yields:
            Raw response chunks in the order the agent produced them.
        """
        try:
            async for chunk in self._upstream_response.aiter_raw():
                yield chunk
        except httpx.HTTPError:
            raise ConnectionError(f"Interrupted response from agent '{self._agent_id}'") from None

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        """Send the response and close its upstream stream afterward."""
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._upstream_response.aclose()


class RequestHandler:
    """Handles request forwarding to agent servers"""

    def __init__(self, agent_urls: Dict[str, str], http_client: httpx.AsyncClient):
        """
        Initialize request handler

        Args:
            agent_urls: Mapping of agent_id to agent base URLs
            http_client: HTTP client for making requests
        """
        self.agent_urls = agent_urls
        self.http_client = http_client

    async def check_agents_health(self) -> Dict[str, Any]:
        """
        Check health status of all configured agents

        Returns:
            Dictionary with status of each agent compatible with SystemHealthResponse
        """
        results = {}

        for agent_id, agent_url in self.agent_urls.items():
            try:
                # Try to connect to agent's health endpoint or root
                response = await self.http_client.get(
                    f"{agent_url}/health/",
                    timeout=5.0
                )
                results[agent_id] = AgentHealthInfo(
                    status="healthy" if response.status_code == 200 else "unhealthy",
                    url=agent_url,
                    status_code=response.status_code
                )
            except httpx.ConnectError:
                results[agent_id] = AgentHealthInfo(
                    status="unavailable",
                    url=agent_url,
                    error="connection_refused"
                )
            except httpx.TimeoutException:
                results[agent_id] = AgentHealthInfo(
                    status="timeout",
                    url=agent_url,
                    error="timeout"
                )
            except Exception as e:
                results[agent_id] = AgentHealthInfo(
                    status="error",
                    url=agent_url,
                    error=str(e)
                )

        # Overall status
        all_healthy = all(agent.status == "healthy" for agent in results.values())

        return {
            "proxy_status": "healthy",
            "overall_agents_status": "healthy" if all_healthy else "degraded",
            "agents": results
        }

    async def forward_request(self, agent_id: str, path: str, request: Request) -> Response:
        """
        Forward the incoming request to the target agent, streaming the
        response body through as it arrives.

        Uploads stream from ASGI on demand. Response chunks are relayed to the
        client as soon as the agent produces it, so streaming transports
        (e.g. SSE task updates from SendStreamingMessage) deliver
        intermediate events in real time instead of one batch at completion.

        Args:
            agent_id: Target agent identifier
            path: Path to forward to the agent
            request: Incoming FastAPI request

        Returns:
            Streaming response relaying the target agent's response

        Raises:
            AgentNotFoundException: When agent_id is not found
            AgentUnavailableException: When agent server is unreachable
            AgentTimeoutException: When agent server times out
            AgentProxyException: When there's an error forwarding the request
        """
        # Check if agent exists
        if agent_id not in self.agent_urls:
            available_agents = list(self.agent_urls.keys())
            raise AgentNotFoundException(agent_id, available_agents)

        # Build target URL. Appended rather than resolved as a relative
        # reference: a first segment with a colon, like the Context
        # extension's ``context:get``, would otherwise be read as a URL scheme
        # and replace the agent's address altogether.
        agent_base_url = self.agent_urls[agent_id]
        # Starlette supplied a decoded route. Quote it before attaching the
        # untouched query, including repeated parameters and percent escapes.
        encoded = quote(path, safe="/:@!$&'()*+,;=-._~")
        target_url = httpx.URL(f"{agent_base_url.rstrip('/')}/{encoded}").copy_with(
            query=request.scope.get("query_string") or None
        )

        try:
            hop = {name.strip().lower() for value in request.headers.getlist("connection")
                   for name in value.split(",")}
            excluded = _REQUEST_HEADERS_MANAGED_BY_PROXY | hop
            headers = [(key, value) for key, value in request.headers.items() if key.lower() not in excluded]

            # ASGI delivers upload chunks and disconnects on the same channel.
            # Only the upload may read it until the last chunk has been sent.
            uploaded = asyncio.Event()

            async def upload() -> AsyncIterator[bytes]:
                async for chunk in request.stream():
                    yield chunk
                uploaded.set()

            # Keep the upstream response open so streaming responses can flow
            # through the proxy without first being buffered in memory.
            upstream_request = self.http_client.build_request(
                method=request.method,
                url=target_url,
                headers=headers,
                content=upload(),
                timeout=_FORWARD_TIMEOUT,
            )
            # A shared HTTPX client must never supply a previous request's cookies.
            if "cookie" not in request.headers or "cookie" in excluded:
                upstream_request.headers.pop("cookie", None)
            response = await self._send_while_client_waits(upstream_request, request, agent_id, uploaded)
            if response is None:
                # Nobody is left to answer; the status only reaches the log.
                request.state.logged_elsewhere = True
                return Response(status_code=499)

            # The agent logs the request it answers; the proxy only relays it.
            request.state.logged_elsewhere = True
            return UpstreamStreamingResponse(
                response,
                self._forwarded_response_headers(response),
                agent_id,
            )

        except ClientDisconnect:
            raise
        except httpx.ConnectError:
            request.state.logged_elsewhere = True
            logger.error(f"Failed to connect to agent '{agent_id}' at {agent_base_url}")
            raise AgentUnavailableException(agent_id)

        except httpx.TimeoutException:
            request.state.logged_elsewhere = True
            logger.error(f"Timeout when connecting to agent '{agent_id}'")
            raise AgentTimeoutException(agent_id)

        except Exception as e:
            request.state.logged_elsewhere = True
            logger.error(f"Error forwarding request to agent '{agent_id}': {str(e)}")
            raise AgentProxyException(agent_id, str(e))

    async def _send_while_client_waits(
        self,
        upstream_request: httpx.Request,
        request: Request,
        agent_id: str,
        uploaded: asyncio.Event,
    ) -> httpx.Response | None:
        """Send the request to the agent, giving up when the client leaves first.

        Waiting for the agent's answer has no time limit (``_FORWARD_TIMEOUT``),
        so without this a request whose client went away - an agent that hangs,
        a dead agent whose port still accepts, a long blocking call - would hold
        its connection to the agent until the agent answered, if ever. During the
        upload, the request stream itself reports a client disconnect.

        Returns:
            The agent's open response, or None once the client has left and
            the request to the agent is cancelled.
        """
        sending = asyncio.ensure_future(
            self.http_client.send(upstream_request, stream=True, follow_redirects=False)
        )
        leaving = asyncio.ensure_future(_client_disconnect(request, uploaded))
        try:
            await asyncio.wait({sending, leaving}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            leaving.cancel()
            if not sending.done():
                sending.cancel()
        try:
            return await sending
        except asyncio.CancelledError:
            if not leaving.cancelled() and leaving.done():
                logger.debug(f"Client left before agent '{agent_id}' answered; its request is cancelled")
                return None
            raise

    @staticmethod
    def _forwarded_response_headers(
        response: httpx.Response,
    ) -> Dict[str, str]:
        """Select headers that remain valid after proxy reframing.

        The proxy consumes upstream transfer framing and lets the downstream
        ASGI server establish new framing. It must therefore omit the original
        content length, transfer encoding, and other hop-by-hop headers.

        Args:
            response: Open upstream HTTP response.

        Returns:
            End-to-end headers safe to attach to the downstream response.
        """
        connection_headers = {
            value.strip().lower()
            for value in response.headers.get('connection', '').split(',')
            if value.strip()
        }
        excluded = _RESPONSE_HEADERS_MANAGED_BY_PROXY | connection_headers
        return {
            name: value
            for name, value in response.headers.items()
            if name.lower() not in excluded
        }


async def _client_disconnect(request: Request, uploaded: asyncio.Event) -> None:
    """Watch for a client disconnect once the upload has finished.

    After the body, ASGI has nothing else for the client to send; any other
    message means the server reports no disconnect, and this waits until it
    is cancelled.
    """
    await uploaded.wait()
    if (await request.receive())["type"] == "http.disconnect":
        return
    await asyncio.Event().wait()
