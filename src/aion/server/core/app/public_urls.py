"""Lazy public-base discovery for the server's own Version credential."""

from __future__ import annotations

import asyncio
from time import monotonic

from aion.api.gql import AionGqlContextClient
from aion.api.gql.client import RuntimePublicUrls as Bases
from aion.core.exceptions import PublicUrlUnavailableError
from aion.core.runtime.public_urls import Mode, Target
from aion.core.settings import api_settings


async def _discover() -> Bases | None:
    async with AionGqlContextClient() as client:
        try:
            return await client.get_runtime_public_urls()
        finally:
            await client.client.http_client.aclose()


class RuntimePublicUrls:
    """Share one in-flight lookup and cache available addresses for one minute."""

    def __init__(self, agent_key: str):
        self._agent_key = agent_key
        self._identity: tuple[str, str] | None = None
        self._pending: asyncio.Task | None = None
        self._expires = 0.0
        self._bases: Bases | None = None

    async def __call__(self, target: Target, mode: Mode) -> tuple[str, str]:
        message = f"Cannot build a {target} {mode} link"
        if not api_settings.has_credentials:
            raise PublicUrlUnavailableError(f"{message}. Configure Aion Version credentials for this server.")
        identity = api_settings.gql_url, api_settings.client_id
        if self._identity != identity:
            self._bases = None
            self._identity = identity
            self._pending = None
        field = f"{target}_{mode}_url"
        if monotonic() >= self._expires or not getattr(self._bases, field, None):
            if self._pending is None:
                self._pending = asyncio.create_task(_discover())
                self._pending.add_done_callback(self._finished)
            try:
                bases = await asyncio.shield(self._pending)
            except Exception:
                raise PublicUrlUnavailableError(f"{message}. Aion URL discovery failed.") from None
            if self._identity != identity or not bases:
                raise PublicUrlUnavailableError(f"{message}. The Version is not registered or has changed.")
            self._bases = bases
            self._expires = monotonic() + 60
        base = getattr(self._bases, field)
        if not base:
            raise PublicUrlUnavailableError(f"{message}. This deployment has no matching Stable address.")
        return base, self._agent_key

    def _finished(self, task: asyncio.Task) -> None:
        if not task.cancelled():
            task.exception()  # A cancelled waiter may have left the lookup running.
        if self._pending is task:
            self._pending = None

    async def close(self) -> None:
        """Cancel a pending discovery and discard all runtime state on shutdown."""
        self._identity = self._bases = None
        if self._pending is not None:
            self._pending.cancel()
            await asyncio.gather(self._pending, return_exceptions=True)
