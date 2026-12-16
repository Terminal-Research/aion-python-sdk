"""Carry invocation headers across MCP 1's background POST writer.

MCP 1 queues JSON-RPC messages to a task started when the session opens.
HTTP hooks in that task see the opener's context. Pair the two ends of
each SDK-owned session during setup, then hand off headers by request ID.
Only W3C trace fields belong in the message. Credentials stay in memory.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

HeaderProvider = Callable[[], Awaitable[dict[str, str]]]


class SessionRequests:
    """One session's pending requests, never shared across connections."""

    def __init__(self, factory: Any) -> None:
        self.factory = factory
        self.provider: HeaderProvider | None = None
        self.pending: dict[int | str, dict[str, str]] = {}

    @classmethod
    def claim(cls, factory: Any, provider: HeaderProvider) -> SessionRequests | None:
        """Allow only the intended HTTP client to take this session's handoff."""
        requests = opening_session.get()
        if requests is None or requests.factory is not factory or requests.provider is not None:
            return None
        requests.provider = provider
        # The writer and receiver inherit context variables when MCP starts them.
        # Do not let clients created by their callbacks join this session.
        opening_session.set(None)
        return requests

    def bind(self, session: Any) -> None:
        # Pooled ADK sessions are returned more than once. Only the first
        # create_session call constructed a client and registered a provider.
        if self.provider is None or not hasattr(session, "_write_stream"):
            return
        # MCP 1 exposes no before-send hook. Decorate just this instance's
        # stream, after initialization and before the session reaches callers.
        session._write_stream = _InvocationStream(session._write_stream, self)

    def take(self, request: Any) -> dict[str, str] | None:
        """Consume headers once, before HTTP sends this session's JSON-RPC POST."""
        if self.pending and request.method == "POST":
            payload = json.loads(request.content)
            if isinstance(payload, dict) and "method" in payload:
                return self.pending.pop(payload.get("id"), None)
        return None


class _InvocationStream:
    """Intercept an outgoing JSON-RPC request while still in its caller's task."""

    def __init__(self, stream: Any, requests: SessionRequests):
        self._stream = stream
        self._requests = requests

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    async def send(self, message: Any) -> None:
        from mcp.types import JSONRPCRequest

        rpc = message.message.root
        if not isinstance(rpc, JSONRPCRequest):
            await self._stream.send(message)
            return

        headers = await self._requests.provider()
        if rpc.method == "tools/call" and "traceparent" in headers:
            params = rpc.params or {}
            meta = params.get("_meta") or {}
            if "traceparent" not in meta:
                trace = {k: headers[k] for k in ("traceparent", "tracestate") if k in headers}
                rpc.params = {**params, "_meta": {**trace, **meta}}

        self._requests.pending[rpc.id] = headers
        try:
            await self._stream.send(message)
        except BaseException:
            self._requests.pending.pop(rpc.id, None)
            raise


opening_session: ContextVar[SessionRequests | None] = ContextVar("aion_mcp_session", default=None)


@contextmanager
def session_setup(factory: Any) -> Iterator[SessionRequests]:
    """Associate one newly created HTTP client with its MCP session."""
    requests = SessionRequests(factory)
    token = opening_session.set(requests)
    try:
        yield requests
    finally:
        opening_session.reset(token)
