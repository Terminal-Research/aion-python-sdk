"""Keep pooled session workers independent of the invocation that opens them.

MCP 1 queues JSON-RPC messages to a task started when the session opens.
HTTP hooks in that task cannot infer the sender. Pair the two ends of
each SDK-owned session during setup, then hand off headers by request ID.
Only W3C trace fields belong in the message. Credentials stay in memory.

MCP 2 forwards each sender's context but also keeps its last copy while
idle. Release the caller from that copy when the operation finishes.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import Context, ContextVar, copy_context
from dataclasses import dataclass, replace
from functools import cache, wraps
from importlib.metadata import version
from typing import Any
from uuid import uuid4

from aion.api.callback_attribution import valid_trace_context

logger = logging.getLogger(__name__)


@cache
def mcp_major() -> int:
    """Identify the transport generation only when an MCP session is requested."""
    return int(version("mcp").split(".", 1)[0])


class InvocationSession:
    """Use a separate initialized session per operation when MCP 1 cannot be bound."""

    def __init__(self, open_session):
        self._open_session = open_session
        logger.warning("Cannot safely reuse this MCP 1 transport. Using invocation-scoped sessions.")

    def __getattr__(self, method):
        if method.startswith("_"):
            raise AttributeError(method)

        async def invoke(*args, **kwargs):
            async with self._open_session(method) as session:
                return await getattr(session, method)(*args, **kwargs)

        return invoke


HeaderProvider = Callable[[], Awaitable[dict[str, str]]]


@dataclass(repr=False)
class _Sender:
    """A transport may keep this reference after the request releases its context."""

    context: Context | None
    parent: dict[str, str]


class SessionRequests:
    """One session's pending requests, never shared across connections."""

    def __init__(self, factory: Any) -> None:
        self.factory = factory
        self.provider: HeaderProvider | None = None
        self._sender: ContextVar[_Sender | None] = ContextVar("aion_mcp_sender", default=None)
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

    async def open(self, create, *args, **kwargs):
        """Start pooled ADK workers and scope the transport's outgoing requests."""
        async def connect():
            session = await create(*args, **kwargs)
            # Bind before leaving the task that published the session. A
            # cancelled waiter must not leave an unbound session in the pool.
            if mcp_major() == 2:
                if self.provider is not None:
                    self._bind_sender(session)
                return session
            return session if self.bind(session) else None

        # ADK starts tasks inside create_session, including on reconnect.
        # Inheriting the caller's context would retain the user's runtime,
        # signed attribution and trace for the entire life of the pool.
        return await self._isolated(connect(), opening=True)

    def _bind_sender(self, session):
        # Unlike MCP 1's single writer, MCP 2 propagates the sender's
        # context. Wrap only the new session that claimed our HTTP factory.
        # Pool hits keep the same wrapper and session identity.
        send = session.send_request

        @wraps(send)
        async def send_request(request, *args, **kwargs):
            # MCP 2 can overwrite ADK's explicit parent with a new root
            # span inside the isolated task. Preserve only the W3C fields.
            meta = getattr(getattr(request, "params", None), "meta", None)
            parent = valid_trace_context(meta) if isinstance(meta, dict) else {}
            return await self._isolated(send(request, *args, **kwargs), parent=parent)

        session.send_request = send_request

    async def _isolated(self, operation, *, opening=False, parent=None):
        # One revocable reference per operation keeps overlapping sends
        # independent. A task or stream can copy it, but once the operation
        # ends even a cancelled send leaves no caller in those copies.
        sender = _Sender(copy_context(), parent or {})
        isolated = Context()
        isolated.run(self._sender.set, sender)
        if opening:
            isolated.run(opening_session.set, self)
        try:
            return await asyncio.create_task(operation, context=isolated)
        finally:
            sender.context = None
            sender.parent.clear()

    def sender_trace(self, current: Callable[[], dict[str, str]]) -> dict[str, str]:
        """Read the caller's parent before serializing the RPC in an isolated worker."""
        sender = self._sender.get()
        if sender is None or sender.context is None:
            return {}
        return sender.parent or sender.context.run(current)

    async def headers(self) -> dict[str, str]:
        """Resolve the handshake or RPC headers in a short-lived copy of the sender's context."""
        sender = self._sender.get()
        if sender is not None and sender.context is not None:
            return await asyncio.create_task(self.provider(), context=sender.context.copy())
        return await self.provider()

    def detached(self) -> bool:
        """Return whether this worker has already outlived its sender."""
        sender = self._sender.get()
        return sender is not None and sender.context is None

    def bind(self, session: Any) -> bool:
        # Pooled ADK sessions are returned more than once. Only the first
        # create_session call constructed a client and registered a provider.
        stream = getattr(session, "_write_stream", None)
        if isinstance(stream, _InvocationStream):
            return stream._requests.factory is self.factory
        if self.provider is None or not callable(getattr(stream, "send", None)):
            return False
        # MCP 1 exposes no before-send hook. Decorate just this instance's
        # stream, after initialization and before the session reaches callers.
        try:
            session._write_stream = _InvocationStream(stream, self)
        except (AttributeError, TypeError):
            return False
        self.bound = True
        # The receive loop may already have entered the original stream.
        stack = getattr(session, "_exit_stack", None)
        if callable(getattr(stack, "callback", None)):
            stack.callback(self.clear)
        return True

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
        if "aion.mcp.rpc" not in request.extensions:
            return None
        method, identifier = request.extensions["aion.mcp.rpc"]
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
