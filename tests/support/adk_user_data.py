"""An ADK agent that keeps ``user:`` state and a ``user:`` artifact, and turns of it run through the executor.

ADK keeps ``user:`` state and ``user:`` artifacts under ``(app_name,
user_id)``, apart from any one session, so what a turn finds there shows
whose data the executor ran it under. ``NoteKeeper`` writes both on
``remember <text>`` and reads both back on anything else; ``say`` runs one
turn of it as the server's request executor does, and answers with what the
agent said.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from typing import Optional
from unittest.mock import Mock

from a2a.types import Message, Part, Role
from google.adk.agents import BaseAgent
from google.adk.events import Event, EventActions
from google.genai import types
from typing_extensions import override

from aion.adk.server.execution.adk_executor import ADKExecutor
from aion.core.runtime.context.models import AionRuntimeContext
from aion.core.runtime.context.registry import AionRuntimeContextRegistry
from aion.server.agent.adapters import ExecutionConfig, StateScope
from aion.server.agent.execution.context.providers import RequestScopeRuntimeContextProvider

__all__ = ["NOTE", "PROFILE", "NoteKeeper", "recalled", "say", "turn_runtime"]

NOTE = "user:note"
"""The ``user:`` state key the agent keeps a note under."""

PROFILE = "user:profile.txt"
"""The ``user:`` artifact the agent keeps the same note in."""


class NoteKeeper(BaseAgent):
    """``remember <text>`` keeps the text in ``user:`` state and a ``user:`` artifact; anything else reads them back."""

    @override
    async def _run_async_impl(self, ctx) -> AsyncGenerator[Event, None]:
        text = ctx.user_content.parts[0].text
        if text.startswith("remember "):
            note = text.removeprefix("remember ")
            await ctx.artifact_service.save_artifact(
                app_name=ctx.app_name,
                user_id=ctx.user_id,
                session_id=ctx.session.id,
                filename=PROFILE,
                artifact=types.Part(text=note),
            )
            yield Event(
                author=self.name,
                invocation_id=ctx.invocation_id,
                actions=EventActions(state_delta={NOTE: note}),
                content=types.Content(role="model", parts=[types.Part(text="kept")]),
            )
            return
        artifact = await ctx.artifact_service.load_artifact(
            app_name=ctx.app_name, user_id=ctx.user_id, session_id=ctx.session.id, filename=PROFILE
        )
        turns = len([event for event in ctx.session.events if event.author == "user"])
        yield Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            content=types.Content(
                role="model",
                parts=[types.Part(text=recalled(ctx.session.state.get(NOTE), artifact.text if artifact else None, turns))],
            ),
        )


def recalled(state: Optional[str], artifact: Optional[str], turns: int) -> str:
    """What the agent answers a recall with: its ``user:`` state, its ``user:`` artifact, the session's user turns."""
    return f"state={state} artifact={artifact} turns={turns}"


@contextmanager
def turn_runtime() -> Iterator[None]:
    """The runtime context registry as the server has it during a turn."""
    AionRuntimeContextRegistry.set_provider(RequestScopeRuntimeContextProvider())
    AionRuntimeContextRegistry.set_current_context(AionRuntimeContext())
    try:
        yield
    finally:
        AionRuntimeContextRegistry.set_current_context(None)
        AionRuntimeContextRegistry.clear_provider()


async def say(executor: ADKExecutor, scope: StateScope, context_id: str, text: str) -> Optional[str]:
    """Run one turn of ``scope`` in ``context_id``; the agent's last answer."""
    task_id = f"t-{uuid.uuid4().hex}"
    request = Mock(
        task_id=task_id,
        context_id=context_id,
        message=Message(message_id=f"m-{uuid.uuid4().hex}", role=Role.ROLE_USER, parts=[Part(text=text)]),
        current_task=None,
    )
    config = ExecutionConfig(task_id=task_id, context_id=context_id, state_scope=scope)
    answers = [
        part.text
        for event in [event async for event in executor.stream(request, config)]
        if getattr(event, "status", None) is not None and event.status.HasField("message")
        for part in event.status.message.parts
        if part.text
    ]
    return answers[-1] if answers else None
