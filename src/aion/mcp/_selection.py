"""Adapter-local, complete tool selections. No framework or server dependencies."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic
from weakref import WeakValueDictionary

from aion.api.control_plane import AionControlPlanePaths
from aion.api.http import aion_jwt_manager
from aion.core.exceptions import AionCapabilityResolutionError
from aion.core.runtime.context import get_aion_runtime_context
from aion.core.runtime.context._execution import _current
from ._authority import _Stamp, _stamp
from .endpoints import _batch, _effective, _explicit_fallback

_STALE = "The MCP selection changed. Request a new model decision before calling a tool."
_context = ContextVar("mcp_selection_context", default=None)


@dataclass(frozen=True)
class _Key:
    origin: str
    owner: object
    execution: object
    references: tuple
    settings: tuple
    manager_id: int


class _Entry:
    """One generation. Retiring it never retargets an outstanding call."""

    def __init__(self, cache, key):
        self.cache = cache
        self.key = key
        self.tools = ()
        self.deadline = 0
        self.invalid = False
        self.retired = False
        self.closed = False
        self.active = 0
        self.resources = AsyncExitStack()
        self.slot = None

    def invalidate(self):
        self.invalid = True
        self.cache._retire(self)

    def release(self):
        self.active -= 1
        if self.retired and not self.active:
            self.cache._dispose(self)

    def require_valid(self):
        if self.invalid or self.closed or self.cache.closed:
            raise AionCapabilityResolutionError(_STALE)

    async def guard(self, token, context):
        self.require_valid()
        active = _active.get()
        if active is None or active.entry is not self:
            raise AionCapabilityResolutionError(_STALE)
        await active.check(token, context)


_active: ContextVar[_Binding | None] = ContextVar("mcp_active", default=None)


@dataclass(repr=False)
class _Binding:
    """A per-invocation view of a shared selection, retained only by this turn's tools."""

    entry: _Entry
    stamp: _Stamp
    manager: object
    fallback: object
    references: tuple
    templates: tuple

    async def check(self, token, context):
        self.entry.require_valid()
        if not self.stamp.current() or self.stamp != await _stamp(self.manager, token, context):
            raise AionCapabilityResolutionError(_STALE)
        if (self.templates and context is not None and context is not self.fallback
                and _effective(context, self.references, self.templates) != self.entry.key.references):
            raise AionCapabilityResolutionError(_STALE)

    @asynccontextmanager
    async def calling(self, context=None):
        """Validate before dispatch and carry only this sender's attribution into the transport."""
        context = context or get_aion_runtime_context() or self.fallback
        self.entry.active += 1
        active = _active.set(self)
        reset = _context.set(context)
        try:
            await self.check(await self.manager.get_token(), context)
            yield
        finally:
            _context.reset(reset)
            _active.reset(active)
            self.entry.release()


class _SelectionCache:
    """A bounded LRU of complete, context-independent inventories and their direct implementations."""

    def __init__(self, capacity=32):
        self.capacity = capacity
        self.entries = OrderedDict()
        self._locks = WeakValueDictionary()
        self._closing = set()
        self._live = set()
        self.closed = False

    async def select(self, context, references, templates, manager, base_url, load, settings=(), *,
                     request_dependency=None, new_decision=True):
        manager = manager or aion_jwt_manager
        origin = AionControlPlanePaths(base_url).api_base_url()
        effective = _effective(context, references, templates)
        token = await manager.get_token()
        stamp = await _stamp(manager, token, context)
        key = _Key(origin, stamp.owner, stamp.execution, effective, settings, id(manager))
        invocation = _current.get()
        reusable = stamp.reusable and request_dependency is None
        if invocation and request_dependency is not None:
            # Keep an unhashable factory's identity stable only within this invocation.
            invocation.local[self, id(request_dependency)] = request_dependency
        local_key = (self, key, stamp.unknown_credential, id(request_dependency))
        # Each waiter owns its own cancellation and can retry a failed leader.
        lock_key = key if reusable else (key, stamp.invocation or object())
        lock = self._locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            if self.closed:
                raise AionCapabilityResolutionError(_STALE)
            if invocation and invocation.closed:
                raise AionCapabilityResolutionError(_STALE)
            # An unverified credential change or a different runtime
            # reference looks like a cache miss, even without invalidation.
            # Pin this resolver's last successful choice to the turn so a
            # tools node cannot discover another account for an old call.
            # A refreshed bearer for the same verified owner keeps its key.
            if invocation and not new_decision and invocation.local.get(self, local_key) != local_key:
                raise AionCapabilityResolutionError(_STALE)
            entry = invocation.local.get(local_key) if invocation else None
            # A different turn can invalidate this entry while our model
            # is deciding. Even a warm replacement may point at a different
            # account with the same tool name. Leave the original entry for
            # binding.check to reject unless the caller will ask the model again.
            if entry is None or (entry.invalid and new_decision):
                entry = self.entries.get(key) if reusable else None
                if entry is not None and monotonic() >= entry.deadline:
                    self._retire(entry)
                    entry = None
                if entry is None:
                    entry = _Entry(self, key)
                    binding = _Binding(entry, stamp, manager, _explicit_fallback(context), references, templates)
                    await self._load(binding, token, context, load)
                    if reusable and entry.deadline > monotonic():
                        self._publish(key, entry)
                    elif invocation is None:
                        # An unscoped snapshot owns resources but must never be looked up again.
                        self._publish(object(), entry)
                    else:
                        entry.retired = True
                else:
                    self.entries.move_to_end(key)
                if invocation:
                    invocation.local[local_key] = entry
                    entry.active += 1
                    invocation.on_exit.append(entry.release)
            binding = _Binding(entry, stamp, manager, _explicit_fallback(context), references, templates)
            await binding.check(await manager.get_token(), context)
            if invocation:
                invocation.local[self] = local_key
            return binding

    async def _load(self, binding, token, context, load):
        entry = binding.entry
        origin, effective = entry.key.origin, entry.key.references
        start = monotonic()
        try:
            async with binding.calling(context):
                endpoints, age = await _batch(effective, token, binding.manager, origin, context)
                clean = [e._for_pool(_context, invalidate=entry.invalidate, guard=entry.guard) for e in endpoints]
                entry.tools = tuple(await load(clean, entry.resources))
                await binding.check(await binding.manager.get_token(), context)
                entry.deadline = start + min(age, 60)
            self._live.add(entry)
        except BaseException:
            if not entry.closed:
                await entry.resources.aclose()
            raise

    def _publish(self, key, entry):
        self.entries[key] = entry
        entry.slot = key
        if len(self.entries) > self.capacity:
            self._retire(next(iter(self.entries.values())))

    def _retire(self, entry):
        if self.entries.get(entry.slot) is entry:
            del self.entries[entry.slot]
        entry.retired = True
        if not entry.active:
            self._dispose(entry)

    def _dispose(self, entry):
        if entry.closed:
            return
        entry.closed = True
        self._live.discard(entry)
        task = asyncio.create_task(entry.resources.aclose())
        self._closing.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task):
        self._closing.discard(task)
        if not task.cancelled() and task.exception():
            asyncio.get_running_loop().call_exception_handler({
                "message": "Failed to close an MCP selection", "exception": task.exception(),
            })

    async def close(self):
        self.closed = True
        for entry in tuple(self._live):
            self._retire(entry)
        if self._closing:
            await asyncio.gather(*self._closing)
