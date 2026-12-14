"""ADK's own ``Runner``, set up so that the server decides what is stored and where.

The server runs an agent the way ADK does: through ``Runner.run_async``.
The Runner picks the agent that answers a message, resumes a paused
invocation, writes the user's message and the agent's events to the session
and drives the agent. Nothing of that is repeated here.

What stays the server's is everything the Runner is given:

- the session, artifact and memory services are the server's own, and no
  credential service is passed; the memory service is reached through
  ``TurnMemoryService``, which keeps a gateway conversation's memory to that
  conversation (``memory_owner``);
- the agent runs in an ADK ``App``: the agent's own, when the agent was
  given as one - its plugins, events compaction and context cache run with
  it - or one the server makes around the agent; the server's plugin
  ``ModelErrorAnswers`` runs first in either;
- every write to the session goes through ``TurnSessionService``, where the
  turn in progress decides whether an event is kept and prepares it, and
  where a file the event carries inline is stored and kept by its address
  (``session_files``);
- the invocation context is ``AionInvocationContext``, carrying the Aion
  runtime context of the request;
- the run configuration and resumability are fixed by ``build_runner`` and
  ``run_config``, not left to ADK's defaults: the model streams its answer
  unless the agent's ``capabilities.streaming`` is false.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Optional, Protocol, Union

from aion.adk.authoring.invocation import AionInvocationContext
from aion.adk.server.constants import MODEL_ERROR_ANSWER_KEY
from aion.adk.server.execution.session_files import kept_in_session, with_content_of
from aion.core.exceptions import AionError
from aion.core.runtime.context.registry import AionRuntimeContextRegistry
from aion.server.agent.adapters import memory_owner
from aion.server.tasks.turns import check_turn_holds_context
from google.adk.agents import BaseAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.run_config import RunConfig, StreamingMode, ToolThreadPoolConfig
from google.adk.apps import App, ResumabilityConfig
from google.adk.artifacts import BaseArtifactService
from google.adk.events import Event
from google.adk.memory import BaseMemoryService
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.runners import Runner
from google.adk.sessions import BaseSessionService, Session

__all__ = [
    "APP_NAME",
    "RUN_CONFIG",
    "WHOLE_RUN_CONFIG",
    "AionRunner",
    "MemoryOwnerUnavailableError",
    "ModelErrorAnswers",
    "Turn",
    "TurnMemoryService",
    "TurnSessionService",
    "build_runner",
    "run_config",
    "running_turn",
    "server_app",
]

APP_NAME = "aion_agent"
"""The name of the ADK ``App`` the agent runs in, whatever name the agent's
own App has. ADK requires an identifier there; sessions, memory and
artifacts are keyed by the Runner's ``app_name``, which is the Aion agent
id."""

RUN_CONFIG = RunConfig(
    response_modalities=["TEXT"],
    streaming_mode=StreamingMode.SSE,
    tool_thread_pool_config=ToolThreadPoolConfig(),
)
"""How every invocation of a streaming agent runs: text out, streamed as the
model produces it, synchronous tools in ADK's tool thread pool.

A synchronous function tool would otherwise run on the server's event loop
and stop every other conversation of the process until it returns. ADK runs
it in a thread pool of its own instead - one per event loop, four threads,
``ToolThreadPoolConfig``'s default - from google-adk 2.11, the first version
that reads this setting outside live streaming; on earlier versions such a
tool still runs on the event loop. Only the tool's function goes to the pool
(and, from google-adk 2.12, the synchronous nodes a ``NodeTool`` runs):
asynchronous tools, and every other kind of tool, stay on the loop. The
synchronous tools of one model response then run at the same time, each in
its thread, so a synchronous tool must be thread-safe, and it has no running
event loop (``asyncio.get_running_loop()`` raises). Its ``emit_*`` calls
reach the client while it runs (``ADKEventQueue``)."""

WHOLE_RUN_CONFIG = RunConfig(
    response_modalities=["TEXT"],
    streaming_mode=StreamingMode.NONE,
    tool_thread_pool_config=ToolThreadPoolConfig(),
)
"""How every invocation of an agent that does not stream runs
(``capabilities.streaming: false``): text out, each model response whole,
synchronous tools in ADK's tool thread pool, as in ``RUN_CONFIG``."""


def run_config(*, streaming: bool) -> RunConfig:
    """The run configuration of an agent that streams its answer, or does not."""
    return RUN_CONFIG if streaming else WHOLE_RUN_CONFIG


class Turn(Protocol):
    """One turn in progress, as the Runner's services see it."""

    def started(self, invocation_context: AionInvocationContext) -> None:
        """Take the invocation context the Runner created for this turn."""

    def keeps(self, event: Event) -> bool:
        """Prepare ``event`` for the session; False leaves it out of the session."""

    @property
    def session_id(self) -> Optional[str]:
        """The session the turn runs in - its A2A context - once the Runner has started it."""

    @property
    def failed_model_calls(self) -> set[tuple[str, Optional[str]]]:
        """The agents, by name and branch, whose model call failed and has no response in its place yet."""


_TURN: ContextVar[Optional[Turn]] = ContextVar("aion_adk_turn", default=None)


@contextmanager
def running_turn(turn: Turn) -> Iterator[None]:
    """Make ``turn`` the one the Runner's services report to in this context.

    Entered before the task that drives the Runner is created, so that the
    task and the code reading its events share the turn.
    """
    token = _TURN.set(turn)
    try:
        yield
    finally:
        _TURN.reset(token)


class TurnSessionService(BaseSessionService):
    """The server's session service as the Runner sees it.

    Every call goes to the wrapped service unchanged, except
    ``append_event`` and ``append_events``: the turn in progress is asked
    about each event first (``Turn.keeps``),
    so one place decides what a session holds, whoever writes - the Runner,
    for the user's message and the agent's events, or the server, for what
    the agent sent through the thread. The session service is given a copy
    of the event with its inline files stored and named by their address
    (``kept_in_session``); the event goes back to the writer as it was, and
    the invocation's session goes on with its content (``with_content_of``).

    A turn that no longer holds its context is stopped before an event is
    stored (``aion.server.tasks.turns.check_turn_holds_context``); a partial
    event, which no session service stores, is not checked.
    """

    def __init__(self, inner: BaseSessionService) -> None:
        self._inner = inner

    @property
    def inner(self) -> BaseSessionService:
        """The session service every call is passed on to."""
        return self._inner

    async def create_session(self, **kwargs: Any) -> Session:
        return await self._inner.create_session(**kwargs)

    async def get_session(self, **kwargs: Any) -> Optional[Session]:
        return await self._inner.get_session(**kwargs)

    async def list_sessions(self, **kwargs: Any) -> Any:
        return await self._inner.list_sessions(**kwargs)

    async def delete_session(self, **kwargs: Any) -> None:
        await self._inner.delete_session(**kwargs)

    async def get_user_state(self, **kwargs: Any) -> Any:
        return await self._inner.get_user_state(**kwargs)

    async def flush(self) -> None:
        flush = getattr(self._inner, "flush", None)
        if flush is not None:
            await flush()

    async def flush_session(self, *, app_name: str, user_id: str, session_id: str) -> None:
        """Flush one session's buffered writes, by the wrapped service's own call when it has one.

        ADK 2.15 added the call; a wrapped service of an earlier release
        flushes everything instead, as ADK's default does.
        """
        flush_session = getattr(self._inner, "flush_session", None)
        if flush_session is None:
            await self.flush()
            return
        await flush_session(app_name=app_name, user_id=user_id, session_id=session_id)

    async def append_event(self, session: Session, event: Event) -> Event:
        turn = _TURN.get()
        if turn is not None and not turn.keeps(event):
            return event
        if not event.partial:
            await check_turn_holds_context()
        kept = await kept_in_session(event)
        appended = await self._inner.append_event(session=session, event=kept)
        if kept is event:
            return appended
        with_content_of(session, event)
        return event

    async def append_events(self, session: Session, events: list[Event]) -> list[Event]:
        """Append ``events`` in order, each as ``append_event`` does, in one call to the wrapped service.

        The turn decides about each event, and the ones it refuses come back
        as they are. The rest go to the wrapped service together, through
        its ``append_events`` - ADK 2.15 added the call, and a service that
        implements it stores all of them or none - or one by one to a
        service of an earlier release.
        """
        turn = _TURN.get()
        written = [
            (event, await kept_in_session(event))
            for event in events
            if turn is None or turn.keeps(event)
        ]
        kept = [copy for _, copy in written]
        if any(not copy.partial for copy in kept):
            await check_turn_holds_context()
        append_events = getattr(self._inner, "append_events", None)
        if append_events is not None:
            appended = await append_events(session=session, events=kept) if kept else []
        else:
            appended = [await self._inner.append_event(session=session, event=copy) for copy in kept]
        returned = {}
        for (event, copy), stored in zip(written, appended):
            if copy is event:
                returned[id(event)] = stored
            else:
                with_content_of(session, event)
                returned[id(event)] = event
        return [returned.get(id(event), event) for event in events]


class MemoryOwnerUnavailableError(AionError, RuntimeError):
    """A gateway conversation's memory was reached with no conversation to keep it under."""


class TurnMemoryService(BaseMemoryService):
    """The server's memory service as the Runner sees it: each call under the turn's memory owner.

    The Runner names the memory by ``app_name`` and ``user_id``, the agent
    and the conversation's state owner. A private conversation's memory is
    its owner's, so the call goes on as it is. A gateway conversation's
    state owner is shared by every conversation of the receiving agent in
    its environment, so its memory is the conversation's own:
    ``memory_owner`` of the state owner and the session the call names, or
    else the session of the turn in progress. ADK's ``search_memory`` names
    no session, so outside a turn of the server a gateway conversation's
    memory is not reached: ``MemoryOwnerUnavailableError``.
    """

    def __init__(self, inner: BaseMemoryService) -> None:
        self._inner = inner

    @property
    def inner(self) -> BaseMemoryService:
        """The memory service every call is passed on to."""
        return self._inner

    async def add_session_to_memory(self, session: Session) -> None:
        owner = memory_owner(session.user_id, session.id)
        if owner != session.user_id:
            session = session.model_copy(update={"user_id": owner})
        await self._inner.add_session_to_memory(session)

    async def search_memory(self, *, app_name: str, user_id: str, query: str) -> Any:
        return await self._inner.search_memory(app_name=app_name, user_id=_owner(user_id), query=query)

    async def add_events_to_memory(self, **kwargs: Any) -> None:
        kwargs["user_id"] = _owner(kwargs["user_id"], kwargs.get("session_id"))
        await self._inner.add_events_to_memory(**kwargs)

    async def add_memory(self, **kwargs: Any) -> None:
        kwargs["user_id"] = _owner(kwargs["user_id"])
        await self._inner.add_memory(**kwargs)

    async def delete_memory(self, **kwargs: Any) -> None:
        kwargs["user_id"] = _owner(kwargs["user_id"])
        await self._inner.delete_memory(**kwargs)


def _owner(user_id: str, session_id: Optional[str] = None) -> str:
    """The memory owner of a call for ``user_id``, in the session it names or else the turn's."""
    turn = _TURN.get()
    conversation = session_id or (turn.session_id if turn is not None else None)
    try:
        return memory_owner(user_id, conversation)
    except ValueError as error:
        raise MemoryOwnerUnavailableError(
            "A conversation through Aion's gateway keeps its memory to itself, and this call names no "
            "conversation: the memory is reachable only inside a turn of the server"
        ) from error


class AionRunner(Runner):
    """ADK's ``Runner`` whose invocations carry the Aion runtime context."""

    def _create_invocation_context(self, **kwargs: Any) -> AionInvocationContext:
        invocation_context = AionInvocationContext(
            **kwargs,
            aion_runtime_context=AionRuntimeContextRegistry.get_current_context(),
        )
        turn = _TURN.get()
        if turn is not None:
            turn.started(invocation_context)
        return invocation_context

    def _enforce_app_name_alignment(self) -> None:
        """Skip ADK's check that the app name matches the agent's directory.

        The app name here is the Aion agent id by design; ADK's warning
        about a mismatch would send the reader looking for a fault.
        """
        self._app_name_alignment_hint = None


def build_runner(
        agent: Union[BaseAgent, App, Any],
        *,
        app_name: str,
        session_service: BaseSessionService,
        artifact_service: Optional[BaseArtifactService],
        memory_service: Optional[BaseMemoryService] = None,
) -> AionRunner:
    """Build the Runner that runs ``agent`` for the Aion agent ``app_name``.

    The agent runs in an ADK ``App`` (``server_app``): its own, when it is
    given as one, so the App's plugins, events compaction and context cache
    run with it.

    Every invocation is resumable, as in an ADK ``App`` with
    ``ResumabilityConfig(is_resumable=True)``: a run that makes a
    long-running tool call - ``request_input``, a tool confirmation, a
    ``LongRunningFunctionTool`` whose function returns None - stops there,
    and the reply resumes the same invocation. Without it ADK calls the
    model again at once and the user is never asked. A long-running function
    that returns a value does not stop the run: the value is the call's
    response, as in ADK itself.

    Args:
        agent: The root agent or ADK ``Workflow``, or an ADK ``App`` whose
            ``root_agent`` it is.
        app_name: The Aion agent id; sessions, memory and artifacts are
            keyed by it.
        session_service: The server's session service. The Runner writes
            through ``TurnSessionService`` around it.
        artifact_service: The server's artifact service.
        memory_service: The server's memory service: what the agent keeps
            for an owner across conversations, which ``load_memory``,
            ``preload_memory`` and ``search_memory`` read. The agent writes
            it itself, as in ADK - ``add_session_to_memory`` from a callback.
            The Runner reaches it through ``TurnMemoryService``.
    """
    return AionRunner(
        app=server_app(agent),
        app_name=app_name,
        session_service=TurnSessionService(session_service),
        artifact_service=artifact_service,
        memory_service=TurnMemoryService(memory_service) if memory_service is not None else None,
    )


def server_app(agent: Union[BaseAgent, App, Any]) -> App:
    """The ADK ``App`` the server runs ``agent`` in.

    An App given as the agent is kept whole - its root agent, plugins,
    events compaction and context cache, and whatever else ADK adds to it -
    except its name, ``APP_NAME``, and resumability, which is always on;
    the server's plugin ``ModelErrorAnswers`` goes before its own plugins.
    An agent or a Workflow given alone runs in an App of its own with that
    plugin and nothing else set: ADK runs a Workflow root as it runs one
    given to the Runner as its ``node``.
    """
    resumable = ResumabilityConfig(is_resumable=True)
    if isinstance(agent, App):
        return agent.model_copy(update={
            "name": APP_NAME,
            "resumability_config": resumable,
            "plugins": [ModelErrorAnswers(), *agent.plugins],
        })
    return App(name=APP_NAME, root_agent=agent, resumability_config=resumable, plugins=[ModelErrorAnswers()])


class ModelErrorAnswers(BasePlugin):
    """Marks the response an ``on_model_error_callback`` gives in place of a model call that failed.

    When a model call fails, ADK calls the ``on_model_error_callback``
    callbacks of its plugins and of the agent, and the response one of them
    returns takes the call's place: ADK hands it on as the agent's next whole
    event, as it does the response that ends a call that streamed. The
    server's converter tells the two apart by this mark
    (``MODEL_ERROR_ANSWER_KEY`` in the event's ``custom_metadata``, which the
    session keeps with the event). The response passes the
    ``after_model_callback`` callbacks as a model's does, and this plugin
    marks it there; an agent's ``after_model_callback`` that returns a
    response of its own instead gives the converter an unmarked one.

    The plugin runs first of the App's plugins, as ADK stops at the first
    plugin callback that returns something, and returns nothing itself. What
    it notes between the two callbacks is the turn's
    (``Turn.failed_model_calls``).
    """

    def __init__(self) -> None:
        super().__init__(name="aion_model_error_answers")

    async def on_model_error_callback(
            self, *, callback_context: CallbackContext, llm_request: LlmRequest, error: Exception,
    ) -> Optional[LlmResponse]:
        turn = _TURN.get()
        if turn is not None:
            turn.failed_model_calls.add(_agent_run(callback_context))
        return None

    async def after_model_callback(
            self, *, callback_context: CallbackContext, llm_response: LlmResponse,
    ) -> Optional[LlmResponse]:
        turn = _TURN.get()
        if turn is None or llm_response.partial:
            return None
        agent_run = _agent_run(callback_context)
        if agent_run in turn.failed_model_calls:
            turn.failed_model_calls.discard(agent_run)
            llm_response.custom_metadata = {**(llm_response.custom_metadata or {}), MODEL_ERROR_ANSWER_KEY: True}
        return None


def _agent_run(callback_context: CallbackContext) -> tuple[str, Optional[str]]:
    """The agent a callback runs for, by name and branch, as its events carry them.

    google-adk 1 gives a callback no public ``branch``; the branch is the
    invocation context's either way.
    """
    invocation = getattr(callback_context, "_invocation_context", None)
    return callback_context.agent_name, getattr(invocation, "branch", None)
