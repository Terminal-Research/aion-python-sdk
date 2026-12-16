"""The ADK framework executor: runs an agent through ADK's Runner on the server's own services."""

import hashlib
import logging
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any, Optional, TYPE_CHECKING, Union

from a2a.types import TaskArtifactUpdateEvent, TaskStatusUpdateEvent
from aion.server.agent.adapters import (
    LegacyStateError,
    ExecutionConfig,
    AgentFrameworkExecutor,
    StateScope,
    memory_owner,
)
from aion.server.agent.adapters.interfaces.executor import GATEWAY_STATE_OWNER_PREFIX
from aion.server.agent.exceptions import ExecutionError
from aion.core.config.models import AgentConfig
from google.adk.agents import BaseAgent
from google.adk.apps import App
from google.adk.artifacts import BaseArtifactService
from google.adk.memory import BaseMemoryService
from google.adk.sessions import Session, BaseSessionService

from aion.adk.server.artifacts import ArtifactServiceFactory
from aion.adk.server.artifacts.backends.a2a import A2AArtifactService
from aion.adk.server.constants import DEFAULT_USER_ID
from aion.adk.server.memory import MemoryServiceFactory
from aion.adk.server.session import SessionServiceFactory
from aion.adk.server.transformers.a2a_to_adk import ADKTransformer
from aion.server.a2a.replies import reply_mismatch
from aion.server.a2a.utils import empty_input_warning, extract_input_preview
from aion.server.agent.adapters.history import StateMessage
from aion.core.a2a import named_question_id, reply_of
from aion.core.exceptions import TaskFailedError

from .event_converter import ADKToA2AEventConverter
from .pause import (
    CREDENTIAL_CALL,
    PendingCall,
    answered_call,
    asked_call_id,
    lost_reply,
    reply_content,
    task_waiting_calls,
)
from .result_handler import ADKExecutionResultHandler
from .runner import AionRunner, build_runner, run_config
from .stream_executor import ADKStreamExecutor, ADKStreamResult
from .unfinished_calls import closing_events

CREDENTIALS_UNSUPPORTED = (
    "The agent asked for credentials to continue, and this server cannot take them yet."
)
"""Why a task fails when its ADK run asks for credentials (``adk_request_credential``)."""

LONG_RUNNING_UNSUPPORTED = (
    "The agent paused on a long-running tool call, and the installed google-adk cannot resume it "
    "with the reply: that needs google-adk 2.0 or later."
)
"""Why a task fails when its run pauses on a long-running call whose reply the installed ADK would lose (``pause.lost_reply``)."""

if TYPE_CHECKING:
    from a2a.server.agent_execution import RequestContext

AgentEvent = TaskStatusUpdateEvent | TaskArtifactUpdateEvent | StateMessage

logger = logging.getLogger(__name__)


ADK_USER_ID_MAX_LENGTH = 128
"""The longest ``user_id`` google-adk's session tables keep (its ``DEFAULT_MAX_KEY_LENGTH``).

Part of how ``adk_user_id`` names a gateway conversation, so it does not
follow google-adk: a conversation keyed under one limit would not be found
under another.
"""

HASHED_USER_ID_PREFIX = f"{GATEWAY_STATE_OWNER_PREFIX}:sha256="
"""What the ``user_id`` of a gateway conversation starts with when its memory owner does not fit."""


def adk_user_id(scope: StateScope, context_id: str) -> str:
    """ADK's ``user_id`` for a turn of ``context_id``: whose ``user:`` state, ``user:`` artifacts and memory these are.

    ADK keeps ``user:`` state, ``user:`` artifacts and memory under
    ``(app_name, user_id)``, apart from any one session, and finds the
    session itself under ``(app_name, user_id, session_id)``. The
    ``user_id`` is the conversation's ``memory_owner``: a private caller's
    owner scope, the same in all of that caller's conversations, and for a
    conversation through Aion's gateway its state owner together with its
    context. A gateway state owner is the receiving agent in its environment,
    shared by every conversation it has with any user, so each gateway
    conversation keeps its ``user:`` data and memory to itself, and all of its
    participants share its one session.

    google-adk's session tables keep ``user_id`` in
    ``ADK_USER_ID_MAX_LENGTH`` characters. A gateway conversation's memory
    owner holds two UUIDs and the context ID, which the client chooses, so
    one that does not fit is replaced by ``aion.gateway:sha256=`` and the
    SHA-256 of the whole memory owner in hex, 84 characters: every gateway
    conversation has a key, whatever its context ID, and the key of one that
    fits - a context ID of up to 41 characters with the gateway's UUIDs - is
    its memory owner itself. The rule is the same with every session service.
    A private caller's owner is given as it is, whatever its length.

    Two memory owners share a hashed key only where SHA-256 collides, and a
    hashed key equals no key of another form. It has one ``:``. A gateway state
    owner (``aion.gateway:<identity>:<edge>``) has two and a gateway
    conversation's memory owner three, since each part is percent-encoded
    and holds none; a private caller's key either does not start with
    ``aion.gateway:`` or has a second ``:``, before its context. And no
    percent-encoded part holds the ``=``.

    Raises:
        ValueError: A gateway conversation is named with no context.
    """
    owner = memory_owner(scope.state_owner, context_id)
    if scope.gateway is None or len(owner) <= ADK_USER_ID_MAX_LENGTH:
        return owner
    return HASHED_USER_ID_PREFIX + hashlib.sha256(owner.encode("utf-8")).hexdigest()


class ADKExecutor(AgentFrameworkExecutor):
    """The framework executor that runs an ADK agent through ADK's ``Runner``.

    The Runner is given the server's session, artifact and memory services,
    and runs the agent in its ADK ``App`` (``runner.build_runner``); what a
    turn leaves in the session is decided by the turn's ``ADKStreamExecutor``.

    The Runner is built with the executor, when the server loads the agent,
    and closed with it (``aclose``), at the end of a server shutdown. ADK
    gives the Runner the App's plugins to run and to close, and the server
    creates them when it loads the agent; building the Runner then pairs
    every plugin with its ``close()``, whether or not a turn ran, and an App
    ADK refuses to run - two plugins of one name - fails the server's start
    instead of each turn.
    """

    framework = "adk"

    def __init__(
            self,
            agent: Union[BaseAgent, App, Any],
            config: AgentConfig,
            *,
            agent_id: str,
            session_service: Optional[BaseSessionService] = None,
            artifact_service: Optional[BaseArtifactService] = None,
            result_handler: Optional[ADKExecutionResultHandler] = None,
            memory_service: Optional[BaseMemoryService] = None,
    ):
        self.agent = agent
        self.config = config
        self._session_service = session_service or SessionServiceFactory().create()
        self._artifact_service = artifact_service or ArtifactServiceFactory.create()
        self._memory_service = memory_service or MemoryServiceFactory.create()
        self._result_handler = result_handler or ADKExecutionResultHandler()
        self.agent_id = agent_id
        self._runner: Optional[AionRunner] = build_runner(
            agent,
            app_name=agent_id,
            session_service=self._session_service,
            artifact_service=self._artifact_service,
            memory_service=self._memory_service,
        )

    async def aclose(self) -> None:
        """Close the Runner: the App's plugins, the agent's toolsets, the session writes.

        ADK's ``Runner.close`` closes the toolsets of the agent and its
        sub-agents - an MCP toolset's connection among them - and the App's
        plugins, and flushes the session service. The Runner is closed once;
        a failure to close it is logged.
        """
        runner, self._runner = self._runner, None
        if runner is None:
            return
        try:
            await runner.close()
        except Exception:
            logger.error("Closing the ADK Runner failed", exc_info=True)

    def _runner_for(self, agent_id: str) -> AionRunner:
        """The Runner, for a turn of the Aion agent ``agent_id``.

        The Runner keys sessions by the agent it was built for, so a turn of
        another agent is refused rather than run against that agent's state.
        """
        if agent_id != self.agent_id:
            raise ValueError(f"this executor runs the agent '{self.agent_id}', not '{agent_id}'")
        if self._runner is None:
            raise RuntimeError("the executor is closed")
        return self._runner

    async def stream(
            self,
            context: "RequestContext",
            config: Optional[ExecutionConfig] = None,
    ) -> AsyncIterator[AgentEvent]:
        """Stream agent execution using ADK's run_async method.

        Args:
            context: A2A request context with message, metadata, and task information
            config: Execution configuration with context_id

        Yields:
            A2A events converted directly from ADK Events
        """
        async for a2a_event in self._run(context, config, resuming=False):
            yield a2a_event

    async def _run(
            self,
            context: "RequestContext",
            config: Optional[ExecutionConfig],
            *,
            resuming: bool,
    ) -> AsyncIterator[AgentEvent]:
        """Run one turn of the agent, and finish it the way the run ended.

        The turn is one run of ADK's Runner. A turn that resumes a task
        paused on a long-running tool call answers that call: the user's
        message becomes its function response, and the Runner resumes the
        invocation the call belongs to. Only the calls of the invocation the
        task's question asks from are answered (``task_waiting_calls``): a
        call another task of the session left waiting, a cancelled task's
        among them, is never answered by this task's reply. Any other turn
        is the user's message in a new invocation, answered by the agent the
        Runner picks: the root agent, or the sub-agent that spoke last and
        may hand the conversation back (``transfer_to_agent``). Before a new
        invocation, a call an earlier turn left without a response is
        answered with an error in the session (``_close_unfinished_calls``),
        a long-running call another task waits on among them: a reply to
        that task then finds no waiting call and runs as a new turn.

        When several calls wait, the message answers the one it names under
        ``interruptId`` (``answered_call``). The run does not resume, and the
        task waits with a question again, when the message names a call that
        no longer waits - the call asked next is asked again - or when its
        value does not match the named call's ``responseSchema``, which the
        server checked no reply against - that call is asked again.
        """
        task_id = context.task_id or str(uuid.uuid4())
        context_id = ADKTransformer.to_session_id(config) or str(uuid.uuid4())
        converter = ADKToA2AEventConverter(task_id=task_id, context_id=context_id)
        start = time.monotonic()

        try:
            # The input text itself stays on DEBUG: an INFO record travels to
            # logstash, and the user's own words are already kept in the task
            # store under this very context_id.
            logger.info(
                f"Starting ADK stream: context_id={context_id}"
                f"{empty_input_warning(context.message)}"
            )
            logger.debug(f"Input preview: {extract_input_preview(context.message)!r}")

            scope = config.require_state_scope()
            session = await self._get_or_create_session(config, context_id)
            waiting = (
                task_waiting_calls(session.events, asked_call_id(context.current_task)) if resuming else []
            )
            answered = answered_call(waiting, context.message) if waiting else None
            asked_again = self._asked_again(waiting, answered, context) if waiting else None
            if asked_again is not None:
                yield converter.generate_pause(asked_again)
                return
            if answered is not None:
                new_message = reply_content(answered, context.message)
                invocation_id = answered.invocation_id or None
                logger.info(
                    f"Answering the paused call {answered.name} of {answered.author}: "
                    f"context_id={context_id}"
                )
            else:
                new_message = ADKTransformer.transform_context(context)
                invocation_id = None
                await self._close_unfinished_calls(session, context_id)

            stream_exec = ADKStreamExecutor(
                self._runner_for(scope.agent_id),
                converter,
                run_config(streaming=self.config.capabilities.streaming),
            )
            async for a2a_event in stream_exec.execute(
                    user_id=adk_user_id(scope, context_id),
                    session_id=session.id,
                    new_message=new_message,
                    invocation_id=invocation_id,
            ):
                yield a2a_event

            async for a2a_event in self._finalize(
                    stream_exec.result, converter, stream_exec.session or session,
                    context, task_id, context_id,
            ):
                yield a2a_event

            logger.info(f"ADK stream completed: context_id={context_id}, duration={time.monotonic() - start:.3f}s")

        except Exception as e:
            # The request executor decides what the task says and logs the
            # failure once; this adds only how long the run lasted.
            logger.debug(f"ADK stream failed after {time.monotonic() - start:.3f}s: {e}")
            raise ExecutionError(f"Failed to stream agent: {e}") from e
        finally:
            self._forget_turn_artifacts(config, context_id)

    @staticmethod
    def _asked_again(
            waiting: list[PendingCall],
            answered: Optional[PendingCall],
            context: "RequestContext",
    ) -> Optional[PendingCall]:
        """The call whose question the task asks again instead of resuming, or None when the reply answers it.

        A reply that names a call which no longer waits leaves the calls as
        they are, and the call asked next is asked again; one whose value
        does not match the answered call's ``responseSchema`` asks that call
        again, as ADK would refuse it when the run resumes.
        """
        if answered is None:
            logger.warning(
                f"The message answers call {named_question_id(context.message)!r}, which is not waiting; "
                f"asking call {waiting[-1].call_id!r} again"
            )
            return waiting[-1]
        schema = answered.response_schema
        mismatch = reply_mismatch(reply_of(context.message).value, schema) if schema is not None else None
        if mismatch is not None:
            logger.warning(f"The answer to call {answered.call_id!r} does not fit; asking it again: {mismatch}")
            return answered
        return None

    async def _close_unfinished_calls(self, session: Session, context_id: str) -> None:
        """Answer each call an earlier turn left without a response with an error, in the session.

        A turn cancelled while its tool ran, or whose tool raised, leaves the
        call without a response, and so does a task that waits on a
        long-running call when another turn starts; a model service refuses
        the conversation until each has one (``unfinished_calls``).
        """
        closing = closing_events(session.events)
        for event in closing:
            await self._session_service.append_event(session=session, event=event)
        responses = [response for event in closing for response in event.get_function_responses()]
        if responses:
            calls = ", ".join(f"{response.name} ({response.id})" for response in responses)
            logger.info(
                f"Answering {len(responses)} tool call(s) an earlier turn left without a response: "
                f"context_id={context_id}, calls={calls}"
            )

    def _forget_turn_artifacts(self, config: Optional[ExecutionConfig], session_id: str) -> None:
        """Let the artifact service drop the bytes this turn's artifacts held in memory.

        The turn has ended however it ended - the server closes the stream
        once it has handed every event on - so its task holds what reached it.
        """
        service = self._artifact_service
        if not isinstance(service, A2AArtifactService) or config is None:
            return
        if config.task_id is None or config.state_scope is None:
            return
        service.forget_turn(
            app_name=config.state_scope.agent_id,
            user_id=adk_user_id(config.state_scope, session_id),
            session_id=session_id,
            task_id=config.task_id,
        )

    async def _finalize(
            self,
            stream_result: ADKStreamResult,
            converter: ADKToA2AEventConverter,
            session: Any,
            context: "RequestContext",
            task_id: str,
            context_id: str,
    ) -> AsyncIterator[AgentEvent]:
        """Close a streaming section the run left open, then emit result events and the turn's end.

        The end is ``INPUT_REQUIRED`` when the run paused on a long-running
        tool call, and ``COMPLETED`` otherwise. A run whose events reported
        an error (``Event.error_code``) fails the task with that error, as
        ADK's own A2A executor ends such a run: a blocked or cut-off model
        response is not an answer. A request for credentials fails the task
        too: the server cannot take credentials yet. So does a pause on a
        long-running call whose reply the installed ADK would not resume the
        run with (``pause.lost_reply``, google-adk before 2.0): the user is
        not asked a question whose answer would be lost.

        Raises:
            TaskFailedError: An event of the run reported an error, or the
                run paused on ``adk_request_credential``, or on a long-running
                call the installed ADK would not resume.
        """
        if stream_result.error is not None:
            raise TaskFailedError(stream_result.error.reason)

        paused_on = stream_result.paused_on
        if paused_on is not None and paused_on.name == CREDENTIAL_CALL:
            raise TaskFailedError(CREDENTIALS_UNSUPPORTED)
        if paused_on is not None and lost_reply(paused_on, self.agent):
            raise TaskFailedError(LONG_RUNNING_UNSUPPORTED)

        for a2a_event in await converter.finalize_stream():
            yield a2a_event

        for a2a_event in self._result_handler.handle(
                stream_result, converter, session, context, task_id, context_id
        ):
            yield a2a_event

        if paused_on is not None:
            yield converter.generate_pause(paused_on)
        else:
            yield converter.generate_complete()

    async def delete_state(self, config: ExecutionConfig) -> None:
        """Delete the context's ADK session, the artifacts saved under it and their version numbers.

        Keyed as every execution of the context is: the agent as the app,
        ``adk_user_id`` as the user, the context as the session. A gateway
        conversation's session kept under the gateway's state owner alone,
        which no turn reads, is deleted with it; a private conversation has
        the one session. Artifacts kept in the task
        tables go with the context's tasks; this removes the ones the
        artifact service still holds in memory, and the version numbers it
        gave in the context, so a context reused afterwards numbers from 0.
        """
        scope = config.require_state_scope()
        session_id = ADKTransformer.to_session_id(config)
        user_id = adk_user_id(scope, session_id)
        keys = await self._artifact_service.list_artifact_keys(
            app_name=scope.agent_id, user_id=user_id, session_id=session_id
        )
        for filename in keys:
            await self._artifact_service.delete_artifact(
                app_name=scope.agent_id,
                user_id=user_id,
                filename=filename,
                session_id=session_id,
            )
        if isinstance(self._artifact_service, A2AArtifactService):
            await self._artifact_service.forget_context_versions(app_name=scope.agent_id, session_id=session_id)
        for owner in (user_id, scope.state_owner) if scope.gateway is not None else (user_id,):
            session = await self._session_service.get_session(
                app_name=scope.agent_id, user_id=owner, session_id=session_id
            )
            if session is not None:
                await self._session_service.delete_session(
                    app_name=scope.agent_id, user_id=owner, session_id=session_id
                )

    async def discard_undelivered(
            self,
            config: ExecutionConfig,
            event: AgentEvent,
    ) -> None:
        """Remove an artifact that never reached the task from the artifact service.

        The converter loads every artifact it emits from the artifact service,
        which keeps the bytes in memory until the turn ends, and a user-scoped
        artifact for a while after it. An artifact the server could not store
        must not be readable from there by a later turn, since the client
        never received it.

        ``delete_artifact`` is the only removal the ADK interface offers, and
        it takes every version of the name the service holds. In
        ``A2AArtifactService`` that is the in-memory copy alone: versions that
        reached the task are still read back from the task tables, and the
        next save numbers its version after them. Without a database those
        versions are gone with it, as they would be once their time in memory
        ran out.
        """
        if not isinstance(event, TaskArtifactUpdateEvent) or not event.artifact.name:
            return
        scope = config.require_state_scope()
        session_id = ADKTransformer.to_session_id(config)
        await self._artifact_service.delete_artifact(
            app_name=scope.agent_id,
            user_id=adk_user_id(scope, session_id),
            filename=event.artifact.name,
            session_id=session_id,
        )
        logger.info(
            "Removed artifact %r from the artifact service: it never reached the task",
            event.artifact.name,
        )

    async def resume(
            self,
            context: "RequestContext",
            config: ExecutionConfig,
    ) -> AsyncIterator[AgentEvent]:
        """Resume ADK agent execution with new user input.

        A task waits for input when its run paused on a long-running tool
        call; the message answers that call, and the invocation it belongs
        to runs on (``_run``). A task left waiting without one - an outbox Task set
        the state - goes on with the message as an ordinary turn in the same
        session.

        Args:
            context: A2A request context with message, metadata, and task information
            config: Execution configuration with context_id

        Yields:
            A2A events from resumed execution

        Raises:
            ValueError: If context_id is not provided
            ExecutionError: If resume fails
        """
        if not config or not config.context_id:
            raise ValueError("context_id is required to resume execution")

        try:
            logger.info(f"Resuming ADK execution for context: {config.context_id}")

            async for event in self._run(context, config, resuming=True):
                yield event

        except Exception as e:
            logger.debug(f"Failed to resume ADK execution: {e}")
            raise ExecutionError(f"Failed to resume execution: {e}") from e

    async def _get_or_create_session(self, config: ExecutionConfig, session_id: str) -> Session:
        """Get the caller's session for this context, or create it.

        Keyed by ``app_name`` = the Aion agent id and ``user_id`` =
        ``adk_user_id`` (the caller's ``owner_scope``, or the gateway
        conversation's state owner with its context, hashed when it does not
        fit ADK's key), with the A2A
        ``context_id`` as ``session_id``: two users - or two agents on one
        database - that present the same ``context_id`` get two sessions,
        while the participants of one gateway conversation share one.

        Raises:
            LegacyStateError: No such session exists, but one saved before
                sessions were keyed by agent and owner does.
        """
        scope = config.require_state_scope()
        user_id = adk_user_id(scope, session_id)
        session = await self._session_service.get_session(
            app_name=scope.agent_id,
            user_id=user_id,
            session_id=session_id,
        )
        if session:
            logger.debug(f"Session resumed: {session_id}")
            return session

        await self._refuse_legacy_session(session_id)
        logger.info(f"Session created: {session_id}")
        return await self._session_service.create_session(
            app_name=scope.agent_id,
            user_id=user_id,
            session_id=session_id,
        )

    async def _refuse_legacy_session(self, session_id: str) -> None:
        """Refuse a context whose only session was saved under the shared user.

        Before sessions were keyed by agent and owner, every user's session
        for a ``context_id`` was ``(display name, "default-user", context_id)``.
        Such a session cannot be attributed to the caller: reading it could
        show one user another's conversation, and creating a fresh one next
        to it would drop a conversation without a word. Neither happens -
        the turn fails with ``LegacyStateError`` and the old session is left
        as it is.
        """
        legacy = await self._session_service.get_session(
            app_name=self._legacy_app_name(),
            user_id=DEFAULT_USER_ID,
            session_id=session_id,
        )
        if legacy is not None:
            raise LegacyStateError(
                f"context {session_id} has an ADK session that predates per-agent, "
                "per-owner session keys and cannot be attributed to this caller; it is "
                "left untouched until it is migrated or removed"
            )

    def _legacy_app_name(self) -> str:
        """The ``app_name`` sessions were saved under before they carried the agent id."""
        return self.config.name or "aion-adk-agent"
