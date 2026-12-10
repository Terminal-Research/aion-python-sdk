"""A lightweight HTTP callback server for push notification scenarios.

Starts on a free port in a background thread with its own event loop,
records every POST it receives, and lets a test wait until a notification
arrives.  The separate thread ensures the callback handler runs even when
the test's own event loop is busy reading an SSE stream.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading
from dataclasses import dataclass
from typing import Any, Mapping, Optional

__all__ = [
    "CallbackServer",
    "Notification",
    "AUTHORIZATION_HEADER",
    "NOTIFICATION_TOKEN_HEADER",
]

AUTHORIZATION_HEADER = "Authorization"
"""Where the push configuration's scheme and credentials arrive."""

NOTIFICATION_TOKEN_HEADER = "X-A2A-Notification-Token"
"""Where its opaque notification token arrives."""


def _free_port() -> int:
    with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _response(status: int, reason: str) -> bytes:
    """A bodyless HTTP response, which is all this server ever sends."""
    return (
        f"HTTP/1.1 {status} {reason}\r\n"
        "Content-Length: 0\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii")


HTTP_200 = _response(200, "OK")
HTTP_401 = _response(401, "Unauthorized")
HTTP_503 = _response(503, "Service Unavailable")


@dataclass
class Notification:
    """One POST the callback server received.

    Attributes:
        body: The JSON the sender posted.
        headers: Its request headers, as sent.
        accepted: Whether this server answered 200 or refused the delivery.
    """

    body: dict[str, Any]
    headers: dict[str, str]
    accepted: bool = True

    def header(self, name: str) -> Optional[str]:
        """One header by name, matched without regard to case."""
        wanted = name.casefold()
        for key, value in self.headers.items():
            if key.casefold() == wanted:
                return value
        return None


_TERMINAL_STATES = ("TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED")
"""The task states a terminal notification can carry."""


class CallbackServer:
    """An HTTP server that accepts push notification callbacks.

    Runs in a dedicated background thread so the test's event loop does not
    need to be idle for the handler to execute.

    Usage::

        server = await CallbackServer.start()
        try:
            # ... register server.url as push notification target ...
            notifications = await server.wait(timeout=10)
            assert notifications
        finally:
            await server.stop()
    """

    def __init__(
        self,
        port: int,
        required_headers: Optional[Mapping[str, str]] = None,
        unavailable_first: int = 0,
    ) -> None:
        self.port = port
        self.url = f"http://127.0.0.1:{port}/callback"
        self.notifications: list[Notification] = []
        self._required = {name.casefold(): value for name, value in (required_headers or {}).items()}
        self._unavailable_left = unavailable_first
        self._lock = threading.Lock()
        self._arrived = threading.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._server: Optional[asyncio.AbstractServer] = None

    @classmethod
    async def start(
        cls,
        *,
        required_headers: Optional[Mapping[str, str]] = None,
        unavailable_first: int = 0,
    ) -> "CallbackServer":
        """Start the callback server on a free port in a background thread.

        Args:
            required_headers: Headers a delivery must carry, with the exact
                values expected. A request missing one, or carrying another
                value for it, is answered 401 - which is what makes an
                authenticated delivery a claim about the sender rather than a
                header this server happened to write down.
            unavailable_first: How many deliveries, the first ones, are
                answered 503, as a receiver that cannot take them yet.
        """
        port = _free_port()
        instance = cls(port, required_headers, unavailable_first)
        ready = threading.Event()
        instance._thread = threading.Thread(
            target=instance._run_loop, args=(ready,), daemon=True
        )
        instance._thread.start()
        ready.wait(timeout=10)
        return instance

    def _accepts(self, headers: Mapping[str, str]) -> bool:
        """Whether this delivery carries every header this server requires."""
        received = {name.casefold(): value for name, value in headers.items()}
        return all(received.get(name) == value for name, value in self._required.items())

    def _run_loop(self, ready: threading.Event) -> None:
        """Entry point of the background thread: run the server loop."""
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._serve(ready))

    async def _serve(self, ready: threading.Event) -> None:
        """Start the TCP server and run until told to stop."""
        self._server = await asyncio.start_server(
            self._handle_connection, "127.0.0.1", self.port
        )
        ready.set()
        try:
            await self._server.serve_forever()
        except asyncio.CancelledError:
            pass

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Read one HTTP request and answer it: 200, 401 without the required headers, 503 while unavailable."""
        try:
            raw = await asyncio.wait_for(reader.read(1024 * 1024), timeout=10)
            headers_part, _, body = raw.partition(b"\r\n\r\n")
            header_lines = headers_part.decode("utf-8", errors="replace").split("\r\n")

            parsed_headers: dict[str, str] = {}
            for line in header_lines[1:]:
                if ": " in line:
                    key, _, value = line.partition(": ")
                    parsed_headers[key] = value

            content_length = int(
                parsed_headers.get("Content-Length",
                                   parsed_headers.get("content-length", "0"))
            )
            while len(body) < content_length:
                chunk = await asyncio.wait_for(
                    reader.read(content_length - len(body)), timeout=10
                )
                if not chunk:
                    break
                body += chunk

            try:
                parsed_body = json.loads(body) if body else {}
            except json.JSONDecodeError:
                parsed_body = {}

            with self._lock:
                unavailable = self._unavailable_left > 0
                if unavailable:
                    self._unavailable_left -= 1
                accepted = not unavailable and self._accepts(parsed_headers)
                self.notifications.append(
                    Notification(body=parsed_body, headers=parsed_headers, accepted=accepted)
                )
            self._arrived.set()

            writer.write(HTTP_503 if unavailable else HTTP_200 if accepted else HTTP_401)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def wait(self, *, timeout: float = 15.0, count: int = 1) -> list[Notification]:
        """Wait until at least ``count`` notifications have arrived.

        Polls from the calling (test) event loop via a short sleep, since the
        notifications are recorded in a different thread.
        """
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            with self._lock:
                if len(self.notifications) >= count:
                    return list(self.notifications)
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                with self._lock:
                    return list(self.notifications)
            await asyncio.sleep(min(0.1, remaining))

    async def terminal_task(self, *, timeout: float = 15.0) -> Optional[dict]:
        """The first task a notification delivered in a terminal state, as JSON; None if none came within ``timeout``.

        A terminal notification carries the whole ``task``; the others carry
        a ``statusUpdate`` or an ``artifactUpdate``.
        """
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            with self._lock:
                for notification in self.notifications:
                    task = notification.body.get("task", {})
                    if task.get("status", {}).get("state") in _TERMINAL_STATES:
                        return task
            if asyncio.get_event_loop().time() >= deadline:
                return None
            await asyncio.sleep(0.1)

    async def stop(self) -> None:
        """Shut down the server and join the background thread."""
        if self._server is not None and self._loop is not None:
            self._loop.call_soon_threadsafe(self._server.close)
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._loop = None
