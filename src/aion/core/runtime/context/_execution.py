"""Private, non-serializable selection evidence scoped to a server invocation."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256

from aion.core.exceptions import AionAuthenticationError


@dataclass(frozen=True)
class _Owner:
    version: str
    workspace: str | None = None


@dataclass(frozen=True)
class _Execution:
    kind: str
    id: str
    ion: str | None = None


@dataclass(frozen=True)
class _Evidence:
    execution: _Execution
    expires: int


_Verify = Callable[[str, str], Awaitable[_Evidence]]


class _Invocation:
    """Share a successful check across tasks, never across invocation boundaries."""

    def __init__(self, verify: _Verify | None, version: str | None, cached):
        self._verify = verify
        self._cached = cached
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        self._version = version
        self._lock = asyncio.Lock()
        self._binding = None
        self._evidence: _Evidence | None = None
        self.closed = False
        self.local: dict = {}
        self.identity = object()
        self.on_exit: list[Callable[[], None]] = []

    def _bind(self, carrier, owner):
        binding = (sha256(carrier.encode()).digest() if carrier else None, owner)
        if self.closed or self._binding not in (None, binding):
            raise AionAuthenticationError("The active callback or its credential owner changed.")
        if owner and self._version and owner.version != self._version:
            raise AionAuthenticationError("Callback credentials belong to a different Version.")
        self._binding = binding
        return self._version or (owner.version if owner else None)

    def _result(self):
        if self.closed:
            raise AionAuthenticationError("The invocation ended during verification.")
        if self._evidence:
            if time.time() >= self._evidence.expires:
                raise AionAuthenticationError("The signed usage attribution has expired.")
            return self._evidence.execution
        return None

    async def execution(self, carrier: str | None, owner: _Owner | None) -> _Execution | None:
        async with self._lock:
            version = self._bind(carrier, owner)
            if carrier and self._verify and version and self._evidence is None:
                verified = await self._verify(carrier, version)
                if not self.closed:
                    self._evidence = verified
            return self._result()

    def execution_sync(self, carrier: str | None, owner: _Owner | None) -> _Execution | None:
        """Use the invocation loop from worker threads. Never block that loop on its own refresh."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._loop and self._loop.is_running() and loop is not self._loop:
            return asyncio.run_coroutine_threadsafe(self.execution(carrier, owner), self._loop).result()
        if loop is None:
            return asyncio.run(self.execution(carrier, owner))
        version = self._bind(carrier, owner)
        if carrier and self._verify and version and self._evidence is None:
            if self._lock.locked() or not self._cached:
                raise AionAuthenticationError("Use the async loader while verification is in progress.")
            self._evidence = self._cached(carrier, version)
        return self._result()

    def close(self) -> None:
        self.closed = True
        self.local.clear()
        for release in self.on_exit:
            release()
        self.on_exit.clear()
        self._verify = self._cached = self._binding = self._evidence = None


_current: ContextVar[_Invocation | None] = ContextVar("aion_execution", default=None)


@contextmanager
def _invocation(verify: _Verify | None = None, version: str | None = None, cached=None) -> Iterator[_Invocation]:
    invocation = _Invocation(verify, version, cached)
    reset = _current.set(invocation)
    try:
        yield invocation
    finally:
        invocation.close()
        _current.reset(reset)
