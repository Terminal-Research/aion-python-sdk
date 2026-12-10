"""Knowing that a subscription reached a live task, instead of waiting a while for it.

A test that subscribes to a task it holds open, then lets the task finish,
has to release the task only once the subscription is attached: released
first, the task is terminal by the time the subscription is handled, and the
subscription is refused. A subscription to a live task starts with the task
as it is, so its first event says it is attached.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

__all__ = ["subscriptions_attached"]


@contextmanager
def subscriptions_attached(handler: Any) -> Iterator[asyncio.Event]:
    """Set the yielded event when a subscription made through ``handler`` produces its first event.

    Args:
        handler: The request handler whose ``on_subscribe_to_task`` serves
            the subscription; the JSON-RPC routes look the method up on it
            for every request.
    """
    attached = asyncio.Event()
    original = handler.on_subscribe_to_task

    async def on_subscribe_to_task(*args: Any, **kwargs: Any):
        async for event in original(*args, **kwargs):
            attached.set()
            yield event

    handler.on_subscribe_to_task = on_subscribe_to_task
    try:
        yield attached
    finally:
        vars(handler).pop("on_subscribe_to_task", None)
