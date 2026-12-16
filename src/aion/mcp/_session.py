"""Carry invocation headers across MCP 1's background POST writer.

MCP 1 queues JSON-RPC messages to a task started when the session opens.
HTTP hooks in that task see the opener's context. Pair the two ends of
each SDK-owned session during setup, then hand off headers by request ID.
Only W3C trace fields belong in the message. Credentials stay in memory.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import Any
from uuid import uuid4

import httpx

HeaderProvider = Callable[[], Awaitable[dict[str, str]]]


class SessionRequests:
    """One session's pending requests, never shared across connections."""

    def __init__(self, factory: Any) -> None:
        self.factory = factory
        self.provider: HeaderProvider | None = None
        self.bound = False
        self.pending: dict[int | str, dict[str, str]] = {}
        self.resumptions: dict[str, tuple[str, dict[str, str]]] = {}
        self.outgoing: deque[tuple[str | None, int | str | None, dict[str, str]]] = deque()

    @classmethod
    def claim(cls, factory: Any, provider: HeaderProvider) -> SessionRequests | None:
        """Allow only the intended HTTP client to take this session's handoff."""
        requests = opening_session.get()
        if requests is None or requests.factory is not factory or requests.provider is not None:
            return None
        requests.provider = provider
        return requests

    def bind(self, session: Any) -> None:
        # Pooled ADK sessions are returned more than once. Only the first
        # create_session call constructed a client and registered a provider.
        if self.provider is None or not hasattr(session, "_write_stream"):
            return
        # MCP 1 exposes no before-send hook. Decorate just this instance's
        # stream, after initialization and before the session reaches callers.
        self.bound = True
        session._write_stream = _InvocationStream(session._write_stream, self)
        # The receive loop may already have entered the original stream.
        if stack := getattr(session, "_exit_stack", None):
            stack.callback(self.clear)

    def clear(self) -> None:
        """Discard unconsumed credentials on session exit."""
        self.pending.clear()
        self.resumptions.clear()
        self.outgoing.clear()

    def take(self, request: Any) -> dict[str, str] | None:
        """Match an HTTP send to its caller. Never borrow another turn's headers."""
        if request.method == "GET":
            entry = self.resumptions.pop(request.headers.get("last-event-id"), None)
            if entry is not None:
                request.headers["last-event-id"], headers = entry
                return headers
        if request.method != "POST" or not (self.pending or self.outgoing):
            return None
        try:
            payload = json.loads(request.content)
        except (ValueError, httpx.RequestNotRead):
            return None
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            return None
        method, identifier = payload.get("method"), payload.get("id")
        if method is not None and isinstance(identifier, (int, str)):
            return self.pending.pop(identifier, None)
        if self.outgoing and self.outgoing[0][:2] == (method, identifier):
            return self.outgoing.popleft()[2]
        return None


class _InvocationStream:
    """Intercept an outgoing JSON-RPC request while still in its caller's task."""

    def __init__(self, stream: Any, requests: SessionRequests):
        self._stream = stream
        self._requests = requests

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    async def __aenter__(self) -> _InvocationStream:
        await self._stream.__aenter__()
        return self

    async def __aexit__(self, *exc):
        try:
            return await self._stream.__aexit__(*exc)
        finally:
            self._requests.clear()

    async def aclose(self) -> None:
        self._requests.clear()
        await self._stream.aclose()

    async def send(self, message: Any) -> None:
        from mcp.types import JSONRPCRequest

        rpc = message.message.root
        requests = self._requests
        # Server-initiated replies run in the session receiver. That task has
        # no invocation of its own, even when the opener had a signed carrier.
        headers = await requests.provider() if opening_session.get() is not requests else {}
        if not isinstance(rpc, JSONRPCRequest):
            # MCP 1 serializes notifications and responses on the writer itself.
            entry = (getattr(rpc, "method", None), getattr(rpc, "id", None), headers)
            requests.outgoing.append(entry)
            try:
                await self._stream.send(message)
            except BaseException:
                requests.outgoing = deque(item for item in requests.outgoing if item is not entry)
                raise
            return

        if rpc.method == "tools/call" and "traceparent" in headers:
            params = rpc.params or {}
            meta = params.get("_meta") or {}
            if "traceparent" not in meta:
                trace = {k: headers[k] for k in ("traceparent", "tracestate") if k in headers}
                rpc.params = {**params, "_meta": {**trace, **meta}}

        resume = getattr(message.metadata, "resumption_token", None)
        if resume:
            # A background reconnect and a caller can have the same event ID.
            # Use an internal key until the HTTP hook restores the actual ID.
            key = uuid4().hex
            message = replace(message, metadata=replace(message.metadata, resumption_token=key))
            requests.resumptions[key] = (resume, headers)
        else:
            requests.pending[rpc.id] = headers
        try:
            await self._stream.send(message)
        except BaseException:
            if resume:
                requests.resumptions.pop(key, None)
            else:
                requests.pending.pop(rpc.id, None)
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
