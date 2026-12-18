"""Learn that a task reached its outcome, whichever server wrote it.

A turn runs on the server that received its message, but its task may be
ended elsewhere: a cancel that reaches another server writes ``CANCELED`` over
the stored version (a2a-sdk's remote cancellation), and the abandoned-task
sweep writes ``FAILED``. a2a-sdk tells the executing server only when its own
next write meets the new version, which during a long model or tool call may
be minutes later. ``TaskOutcomes.wait`` lets the request executor follow its
own task instead (``AionAgentRequestExecutor``).

``ClusterTaskOutcomes`` is built from a2a-sdk's cluster interfaces only - a
``VersionedTaskStore`` and a ``TaskEventStream`` - so it follows whatever
stream the server runs with: ``PostgresTaskEventStream``
(``aion.server.tasks.event_stream``), which reads the ``task_events`` journal
as soon as PostgreSQL announces a write of the task - within about 10 s for a
write of a server of an earlier version, which announces nothing - or any other
implementation of the interface. A server without a stream runs alone, every
cancel reaches its executor directly, and it has no ``TaskOutcomes``.
"""

from __future__ import annotations

from contextlib import aclosing
from typing import Optional, Protocol

from a2a.server.cluster import TaskEventStream, TaskVersion, VersionedTaskStore
from a2a.types import Task, TaskStatusUpdateEvent

from aion.server.a2a.constants import TERMINAL_TASK_STATES


class TaskOutcomes(Protocol):
    """Waits until a task is stored with its outcome."""

    async def wait(self, task_id: str) -> Optional[int]:
        """Wait until ``task_id`` is stored in a terminal state and return that state.

        Returns:
            The terminal ``TaskState``, or None when following the task ended
            without one.
        """
        ...


class ClusterTaskOutcomes:
    """``TaskOutcomes`` over a2a-sdk's versioned store and the task's event stream.

    The task is read with its version first, and its events are followed from
    that version on, so an outcome written between the two reads is not
    missed. A task not stored yet - a new task whose first write is still on
    its way - is followed from its first event.
    """

    def __init__(self, versioned_store: VersionedTaskStore, event_stream: TaskEventStream) -> None:
        self._store = versioned_store
        self._stream = event_stream

    async def wait(self, task_id: str) -> Optional[int]:
        stored = await self._store.get(task_id, None)
        if stored is not None and stored.task.status.state in TERMINAL_TASK_STATES:
            return stored.task.status.state
        after = stored.version if stored is not None else TaskVersion.MISSING
        async with aclosing(self._stream.subscribe(task_id, after=after)) as events:
            async for versioned in events:
                event = versioned.event
                if isinstance(event, (Task, TaskStatusUpdateEvent)) and event.status.state in TERMINAL_TASK_STATES:
                    return event.status.state
        return None
