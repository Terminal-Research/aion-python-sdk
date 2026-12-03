"""OpenTelemetry tracing middleware that propagates W3C trace context from the execution scope."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

from a2a.utils import DEFAULT_RPC_URL
from aion.server.constants import HEALTH_CHECK_URL
from aion.server.agent.execution.scope import get_execution_scope
from aion.server.opentelemetry import generate_request_span_context, traced
from fastapi import Request, Response
from opentelemetry import context
from opentelemetry.trace import SpanKind
from starlette.middleware.base import BaseHTTPMiddleware

if TYPE_CHECKING:
    from aion.server.agent.execution.scope import AgentExecutionScope


__all__ = ["REQUEST_SPAN_NAME", "TracingMiddleware"]

REQUEST_SPAN_NAME = "aion.server.core.middlewares.tracing.dispatch_request"
"""Name of each HTTP request's span: the parent of every span opened while serving it.

Log lines written while serving a request outside an A2A method's span carry
this name in ``span.name``, so it stays fixed when the code around it moves.
"""


class TracingMiddleware(BaseHTTPMiddleware):
    """Middleware that creates OpenTelemetry span for each HTTP request.

    This middleware ensures that a tracing span is active during the entire
    request lifecycle.
    It also logs request completion with transaction name and status code.

    Args:
        app: The ASGI application
    """

    def __init__(self, app):
        super().__init__(app)
        self.logger = logging.getLogger(__name__)

    async def dispatch(self, request: Request, call_next) -> Response:
        """Process request with active tracing span.

        Creates an OpenTelemetry span for the request using the trace_id
        from the execution scope if available. Logs the request completion
        after the response is generated.

        Args:
            request: Incoming HTTP request
            call_next: Next middleware/handler in chain

        Returns:
            HTTP response from the application
        """
        scope: Optional[AgentExecutionScope] = get_execution_scope()

        # Generate trace context and attach it globally
        trace_context = generate_request_span_context(
            trace_id=scope.inbound.trace.trace_id if scope else None,
            span_id=scope.inbound.trace.span_id if scope else None
        )
        if trace_context:
            token = context.attach(trace_context)
        else:
            token = None

        try:
            return await self.dispatch_request(request, scope, call_next)
        finally:
            if token is not None:
                context.detach(token)

    async def dispatch_request(self, request, scope, call_next):
        """Serve the request inside its span, ``REQUEST_SPAN_NAME``.

        The span continues the platform's trace when the request carries one
        (``dispatch`` attaches it first). a2a-sdk's ``OpenTelemetryPlugin``
        opens the span of an A2A method inside this one
        (``AionRequestHandler``).
        """
        with traced(REQUEST_SPAN_NAME, kind=SpanKind.SERVER):
            self._log_request_received(request, scope)
            response = await call_next(request)
            self._log_request_response(request, response, scope)
            return response

    def _log_request_received(self, request: Request, scope: Optional['AgentExecutionScope']):
        """Log incoming request.

        Args:
            request: The HTTP request object
            scope: Execution scope containing transaction metadata
        """
        if request.url.path == DEFAULT_RPC_URL and request.method == "POST":
            if scope:
                text = f"Received RPC request: {scope.inbound.transaction_name}"
            else:
                text = f"Received RPC request: {request.method} {request.url.path}"

            self.logger.info(text)

    def _log_request_response(self, request: Request, response: Response, scope: Optional['AgentExecutionScope']):
        """Log request completion with transaction name and status code.

        Uses transaction name from execution scope if available,
        otherwise falls back to HTTP method and path.

        A healthy answer to the health probe is not logged: the platform sends
        one every 30 s, and a line per probe would be the bulk of an idle
        agent's log while saying nothing about its work. A probe that fails
        is logged like any other request.

        Args:
            request: The HTTP request object
            response: The HTTP response object
            scope: Execution scope containing transaction metadata
        """
        if request.url.path == HEALTH_CHECK_URL and response.status_code == 200:
            return
        if scope:
            text = f"{scope.inbound.transaction_name} | {response.status_code}"
        else:
            text = f"{request.method} {request.url.path} | {response.status_code}"

        self.logger.info(text)
