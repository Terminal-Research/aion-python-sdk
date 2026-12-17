"""

Middleware for fixing Swagger UI OpenAPI paths in AION proxy server.

This middleware ensures that when accessing agent documentation through the proxy
(e.g., /agents/{agent_id}/docs), the Swagger UI loads the correct OpenAPI schema
from /agents/{agent_id}/openapi.json instead of /openapi.json.
"""
import logging

import json
import re

from starlette.datastructures import Headers
from starlette.responses import Response, HTMLResponse, JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from aion.core.deployment import RUNTIME_ATTEMPT_HEADER
from ..constants import AGENT_PATH_PATTERN, build_agent_path

logger = logging.getLogger(__name__)

class _BufferedResponse:
    """An agent's whole response, as the rewriting below reads it."""

    def __init__(self, start: Message, body: bytes):
        self._start = start
        self.status_code = start["status"]
        self.headers = Headers(raw=start.get("headers", []))
        self._body = body

    @property
    async def body_iterator(self):
        yield self._body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the agent's response on exactly as it came, when it is not rewritten."""
        await send(self._start)
        await send({"type": "http.response.body", "body": self._body, "more_body": False})


class ProxySwaggerUIFixMiddleware:
    """
    Middleware to fix Swagger UI paths for proxied agents.

    When proxying requests to agents, this middleware:
    1. Modifies /docs HTML to load OpenAPI schema from correct proxy path
    2. Modifies /openapi.json to include correct server URLs

    A pure ASGI middleware: every other request and its response pass through
    untouched, streamed as the application sends them; only those two
    responses are read whole to be rewritten.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Rewrite an agent's docs page or OpenAPI schema; pass anything else on as is."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Check if this is a proxied agent request
        match = AGENT_PATH_PATTERN.match(scope["path"])
        if not match:
            await self.app(scope, receive, send)
            return

        agent_id = match.group(1)
        # None when the request addresses an agent's root with no trailing slash,
        # which the pattern matches too because that form is routed as well.
        agent_path = (match.group(2) or '').rstrip('/')

        # Fix paths based on endpoint type
        if agent_path == 'docs' or agent_path.endswith('/docs'):
            fix = self._fix_docs_html
        elif agent_path == 'openapi.json' or agent_path.endswith('/openapi.json'):
            fix = self._fix_openapi_schema
        else:
            await self.app(scope, receive, send)
            return

        start: Message | None = None
        chunks: list[bytes] = []

        async def capture(message: Message) -> None:
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        await self.app(scope, receive, capture)
        if start is None:
            return

        response = _BufferedResponse(start, b"".join(chunks))
        rewritten = await fix(response, agent_id)

        # Rewriting presentation must keep the producing agent's identity.
        # Never substitute the proxy's identity when the upstream omitted it.
        attempt = response.headers.get(RUNTIME_ATTEMPT_HEADER)
        if attempt is not None and rewritten is not response:
            rewritten.headers[RUNTIME_ATTEMPT_HEADER] = attempt
        await rewritten(scope, receive, send)

    @staticmethod
    async def _read_response_body(response: _BufferedResponse) -> bytes:
        """Read full response body from iterator."""
        body = b''
        async for chunk in response.body_iterator:
            body += chunk
        return body

    @staticmethod
    def _create_error_response(body: bytes, response: _BufferedResponse) -> Response:
        """Create error response preserving original content."""
        headers = dict(response.headers)
        headers.pop('content-length', None)
        headers.pop('transfer-encoding', None)
        return Response(
            content=body,
            status_code=response.status_code,
            headers=headers
        )

    async def _fix_docs_html(
            self,
            response: _BufferedResponse,
            agent_id: str
    ) -> Response | _BufferedResponse:
        """
        Fix Swagger UI HTML to use correct OpenAPI URL.

        Replaces relative OpenAPI URL paths with full proxy paths.

        Args:
            response: Response from proxied agent
            agent_id: Agent identifier

        Returns:
            Modified HTML response with corrected OpenAPI URL
        """
        if response.status_code != 200 or 'text/html' not in response.headers.get('content-type', ''):
            return response

        body = b''
        try:
            body = await self._read_response_body(response)
            html = body.decode('utf-8')
            openapi_url = build_agent_path(agent_id, 'openapi.json')

            # Replace OpenAPI URL references
            patterns = [
                (r'url:\s*["\']\/openapi\.json["\']', f'url: "{openapi_url}"'),
                (r'"openapi_url":\s*["\']\/openapi\.json["\']', f'"openapi_url": "{openapi_url}"'),
                (r'https?://[^/"\s]+/openapi\.json', openapi_url),
            ]

            for pattern, replacement in patterns:
                html = re.sub(pattern, replacement, html)

            logger.debug(f"Fixed Swagger UI HTML for agent '{agent_id}': OpenAPI URL set to {openapi_url}")

            modified_content = html.encode('utf-8')
            return HTMLResponse(
                content=modified_content,
                status_code=response.status_code,
                headers={
                    'content-type': 'text/html; charset=utf-8',
                    'content-length': str(len(modified_content))
                }
            )

        except Exception as e:
            logger.error(f"Failed to fix Swagger UI HTML for agent '{agent_id}': {e}", exc_info=True)
            return self._create_error_response(body, response)

    async def _fix_openapi_schema(
            self,
            response: _BufferedResponse,
            agent_id: str
    ) -> Response | _BufferedResponse:
        """
        Fix OpenAPI schema servers section.

        Replaces the servers section with correct proxy prefix.

        Args:
            response: Response from proxied agent
            agent_id: Agent identifier

        Returns:
            Modified JSON response with corrected server URLs
        """
        if response.status_code != 200 or 'application/json' not in response.headers.get('content-type', ''):
            return response

        body = b''
        try:
            body = await self._read_response_body(response)
            schema = json.loads(body)
            agent_prefix = build_agent_path(agent_id)

            schema['servers'] = [
                {
                    'url': agent_prefix,
                    'description': f'Agent: {agent_id} (via AION Proxy)'
                }
            ]

            logger.debug(f"Fixed OpenAPI schema for agent '{agent_id}': Server URL set to {agent_prefix}")

            return JSONResponse(content=schema, status_code=response.status_code)

        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse OpenAPI schema for agent '{agent_id}': {e}", exc_info=True)
            return self._create_error_response(body, response)
        except Exception as e:
            logger.error(f"Failed to fix OpenAPI schema for agent '{agent_id}': {e}", exc_info=True)
            return self._create_error_response(body, response)
