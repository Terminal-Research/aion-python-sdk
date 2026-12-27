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

    def __init__(self, verify: _Verify | None, version: str | None):
        self._verify = verify
        self._version = version
        self._lock = asyncio.Lock()
        self._binding = None
        self._evidence: _Evidence | None = None
        self.closed = False
        self.local: dict = {}

    async def execution(self, carrier: str | None, owner: _Owner | None) -> _Execution | None:
        binding = (sha256(carrier.encode()).digest() if carrier else None, owner)
        async with self._lock:
            if self.closed or self._binding not in (None, binding):
                raise AionAuthenticationError("The active callback or its credential owner changed.")
            if owner and self._version and owner.version != self._version:
                raise AionAuthenticationError("Callback credentials belong to a different Version.")
            self._binding = binding
            version = self._version or (owner.version if owner else None)
            if carrier and self._verify and version and self._evidence is None:
                verified = await self._verify(carrier, version)
                if self.closed:
                    raise AionAuthenticationError("The invocation ended during verification.")
                self._evidence = verified
            if self._evidence:
                if time.time() >= self._evidence.expires:
                    raise AionAuthenticationError("The signed usage attribution has expired.")
                return self._evidence.execution
            return None

    def close(self) -> None:
        self.closed = True
        self.local.clear()
        self._verify = self._binding = self._evidence = None


_current: ContextVar[_Invocation | None] = ContextVar("aion_execution", default=None)


@contextmanager
def _invocation(verify: _Verify | None = None, version: str | None = None) -> Iterator[_Invocation]:
    invocation = _Invocation(verify, version)
    reset = _current.set(invocation)
    try:
        yield invocation
    finally:
        invocation.close()
        _current.reset(reset)
