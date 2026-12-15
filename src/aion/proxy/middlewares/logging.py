"""Request logging middleware for the Aion proxy."""

import json
import logging
from types import SimpleNamespace

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from aion.proxy.constants import HEALTH_CHECK_URL, SYSTEM_HEALTH_CHECK_URL

__all__ = ["ProxyLoggingMiddleware"]

# A healthy answer to a probe is the one request that says nothing about the
# proxy's work: the platform sends one every 30 s, and recording each would be
# the bulk of the log. A probe that fails is logged like any other failure.
_QUIET_PATHS = frozenset({HEALTH_CHECK_URL, SYSTEM_HEALTH_CHECK_URL})


def _log_value(value: str) -> str:
    """Bound caller-controlled values and keep each log entry on one line."""
    return "".join(char if char.isprintable() else " " for char in value[:512])


class ProxyLoggingMiddleware:
    """Middleware that logs each HTTP request passing through the proxy.

    It logs the request's method, path, client and status as the response
    starts. A pure ASGI middleware, so the response itself - a stream from an
    agent among others - passes through as the application sends it.

    Args:
        app: The ASGI application
    """

    def __init__(self, app: ASGIApp):
        self.app = app
        self.logger = logging.getLogger(__name__)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request on and log it once its response starts."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_and_log(message: Message) -> None:
            if message["type"] == "http.response.start":
                self._log_request_response(Request(scope), SimpleNamespace(status_code=message["status"]))
            await send(message)

        await self.app(scope, receive, send_and_log)

    def _log_request_response(self, request: Request, response) -> None:
        """Log proxy request completion with status code.

        A response the agent produced is relayed as is and the agent has logged
        that request, and a forwarding failure is logged with its cause by the
        handler; both set ``request.state.logged_elsewhere`` and stay at debug
        here, whatever the status. Any other failure is the proxy's own and
        never reached an agent, so this line is its only record, at warning.
        A successful health probe is not logged at all.

        Args:
            request: The HTTP request object
            response: The response, or anything with its ``status_code``
        """
        if request.url.path in _QUIET_PATHS and response.status_code == 200:
            return
        # Use a separate namespace from Logstash's HTTP ingestion metadata.
        # The ASGI client may already have been rewritten by trusted proxy
        # middleware; forwarded headers are caller claims, not verified identity.
        details = {
            "method": _log_value(request.method),
            "path": _log_value(request.url.path),
            "status_code": response.status_code,
        }
        if request.client is not None:
            details["client_host"] = _log_value(request.client.host)
            details["client_port"] = request.client.port
        for header, field in (
            ("user-agent", "user_agent"),
            ("host", "host"),
            ("x-forwarded-for", "forwarded_for"),
            ("x-real-ip", "real_ip"),
        ):
            value = request.headers.get(header)
            if value is not None:
                details[field] = _log_value(value)
        # Include diagnostics in text too, for terminal and message-only readers.
        # Do not collect query strings, bodies, cookies, or authorization headers.
        text = (f"{details['method']} {details['path']} | {response.status_code} "
                f"| proxy_request={json.dumps(details, ensure_ascii=True)}")
        extra = {"proxy_request": details}

        logged_elsewhere = getattr(request.state, "logged_elsewhere", False)
        if response.status_code >= 400 and not logged_elsewhere:
            self.logger.warning(text, extra=extra)
        else:
            self.logger.debug(text, extra=extra)
