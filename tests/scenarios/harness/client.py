"""An A2A client pointed at one agent behind a running proxy."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Iterable, Mapping, Optional

import httpx
from a2a.client import Client, ClientCallContext, ClientConfig, ClientFactory
from a2a.client.card_resolver import parse_agent_card
from a2a.client.service_parameters import ServiceParametersFactory, with_a2a_extensions
from a2a.types.a2a_pb2 import (
    AgentCard,
    AuthenticationInfo,
    CancelTaskRequest,
    GetTaskRequest,
    ListTasksRequest,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    SubscribeToTaskRequest,
    Task,
    TaskPushNotificationConfig,
)
from google.protobuf.json_format import ParseDict
from google.protobuf.struct_pb2 import Struct, Value

from .control_plane import DEFAULT_SUBJECT, control_plane
from .recorder import Ev, record_stream

__all__ = [
    "DataAttachment",
    "FileAttachment",
    "PushAuth",
    "ScenarioClient",
    "AGENT_CARD_PATH",
]

AGENT_CARD_PATH = "/.well-known/agent-card.json"
REQUEST_TIMEOUT_SECONDS = 60.0

A2A_VERSION_HEADER = "a2a-version"
A2A_VERSION = "1.0"
"""Protocol version the typed client announces, and so does ``rpc``."""


def _struct(payload: Mapping[str, Any]) -> Struct:
    """A protobuf Struct carrying this mapping."""
    return ParseDict(dict(payload), Struct())


def _value(payload: Mapping[str, Any]) -> Value:
    """A protobuf Value carrying this mapping, which is what ``Part.data`` is."""
    return ParseDict(dict(payload), Value())


@dataclass(frozen=True)
class FileAttachment:
    """A file a scenario sends inline, as ``Part(raw=...)``.

    Attributes:
        name: File name presented with the content.
        media_type: MIME type of the content.
        content: The bytes themselves.
    """

    name: str
    media_type: str
    content: bytes


@dataclass(frozen=True)
class DataAttachment:
    """A structured part a scenario sends, as ``Part(data=...)`` with metadata.

    The shape an event payload travels in: the data is the payload, and the
    metadata names the schema it was written to, which is what the server
    dispatches on.

    Attributes:
        data: The payload object itself.
        metadata: Part metadata, keyed by extension URI.
    """

    data: Mapping[str, Any]
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PushAuth:
    """What the push callback expects the server to present.

    The A2A push configuration carries two independent credentials, and this
    is both of them: ``scheme``/``credentials`` become the ``Authorization``
    header, ``token`` becomes ``X-A2A-Notification-Token``. An empty field is
    one the configuration does not declare.

    Attributes:
        scheme: Authorization scheme, e.g. ``Bearer``.
        credentials: The credentials that follow the scheme.
        token: The opaque notification token.
    """

    scheme: str = ""
    credentials: str = ""
    token: str = ""


def _push_config(url: str, auth: Optional[PushAuth]) -> TaskPushNotificationConfig:
    """The push configuration a scenario registers with a message."""
    config = TaskPushNotificationConfig(url=url)
    if auth is None:
        return config
    if auth.token:
        config.token = auth.token
    if auth.scheme or auth.credentials:
        config.authentication.CopyFrom(
            AuthenticationInfo(scheme=auth.scheme, credentials=auth.credentials)
        )
    return config


def _pin_card_to(card: AgentCard, url: str) -> AgentCard:
    """Point every interface of a card at one URL.

    An agent card names the port the agent itself listens on. Through the
    proxy that address is reachable, but talking to it would bypass the
    entry point a deployment actually exposes, so the scenarios rewrite the
    card to the proxy route they fetched it from.
    """
    pinned = AgentCard()
    pinned.CopyFrom(card)
    for interface in pinned.supported_interfaces:
        interface.url = url
    return pinned


class ScenarioClient:
    """Talks to one agent and hands back recorded events.

    Built around two A2A clients over the same HTTP connection: a streaming
    one, which is how a deployment is normally driven, and a unary one for
    the scenarios that assert on the single Task a non-streaming send
    returns.
    """

    def __init__(self, base_url: str, agent_id: str, card: AgentCard, http_client: httpx.AsyncClient) -> None:
        self.base_url = base_url.rstrip("/")
        self.agent_id = agent_id
        self.card = card
        self._http = http_client
        self._clients: dict[bool, Client] = {}

    @property
    def agent_url(self) -> str:
        """Proxy route of this agent."""
        return f"{self.base_url}/agents/{self.agent_id}"

    @classmethod
    async def connect(
            cls,
            base_url: str,
            agent_id: str,
            *,
            subject: str = DEFAULT_SUBJECT,
            token: Optional[str] = None,
    ) -> "ScenarioClient":
        """Fetch the agent card through the proxy and build the clients.

        Every request the clients make carries an anonymous session token for
        ``subject``, signed by the scenarios' stand-in control plane. Clients
        of one subject are one caller to the server; a scenario about
        isolation connects two with different subjects. ``token`` replaces
        that session token - an invocation token of the control plane's
        (``invocation_token``), for a scenario about the participants of a
        gateway conversation.
        """
        http_client = httpx.AsyncClient(
            timeout=REQUEST_TIMEOUT_SECONDS,
            headers={"Authorization": f"Bearer {token or control_plane().token(subject)}"},
        )
        agent_url = f"{base_url.rstrip('/')}/agents/{agent_id}"
        try:
            response = await http_client.get(f"{agent_url}{AGENT_CARD_PATH}")
            response.raise_for_status()
            card = _pin_card_to(parse_agent_card(response.json()), agent_url)
        except Exception:
            await http_client.aclose()
            raise
        return cls(base_url, agent_id, card, http_client)

    def _client(self, streaming: bool) -> Client:
        """The A2A client for this transport mode, built once."""
        if streaming not in self._clients:
            factory = ClientFactory(ClientConfig(streaming=streaming, httpx_client=self._http))
            self._clients[streaming] = factory.create(self.card)
        return self._clients[streaming]

    @staticmethod
    def _call_context(extensions: Iterable[str]) -> Optional[ClientCallContext]:
        """Ask for these extensions on the wire, via the A2A-Extensions header."""
        uris = list(extensions)
        if not uris:
            return None
        return ClientCallContext(
            service_parameters=ServiceParametersFactory.create([with_a2a_extensions(uris)])
        )

    def build_message(
        self,
        text: str,
        *,
        task_id: Optional[str] = None,
        context_id: Optional[str] = None,
        extensions: Iterable[str] = (),
        files: Iterable[FileAttachment] = (),
        data: Iterable[DataAttachment] = (),
        message_metadata: Optional[Mapping[str, Any]] = None,
    ) -> Message:
        """The user message a scenario sends: its text, then any attachments."""
        message = Message(
            message_id=uuid.uuid4().hex,
            role=Role.ROLE_USER,
            parts=[Part(text=text)],
        )
        for attachment in files:
            message.parts.append(
                Part(
                    raw=attachment.content,
                    media_type=attachment.media_type,
                    filename=attachment.name,
                )
            )
        for structured in data:
            part = Part(data=_value(structured.data))
            if structured.metadata:
                part.metadata.CopyFrom(_struct(structured.metadata))
            message.parts.append(part)
        if message_metadata:
            message.metadata.CopyFrom(_struct(message_metadata))
        if task_id:
            message.task_id = task_id
        if context_id:
            message.context_id = context_id
        for uri in extensions:
            message.extensions.append(uri)
        return message

    async def send(
        self,
        text: str,
        *,
        task_id: Optional[str] = None,
        context_id: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        extensions: Iterable[str] = (),
        files: Iterable[FileAttachment] = (),
        data: Iterable[DataAttachment] = (),
        message_metadata: Optional[Mapping[str, Any]] = None,
        push_notification_url: Optional[str] = None,
        push_auth: Optional[PushAuth] = None,
        stream: bool = True,
        return_immediately: bool = False,
    ) -> list[Ev]:
        """Send one message and record everything that came back.

        ``return_immediately`` asks the server to answer with the task as
        soon as it exists rather than once the turn has ended - how the hosted
        platform sends, learning the rest through the push callback.
        """
        request = SendMessageRequest(
            message=self.build_message(
                text,
                task_id=task_id,
                context_id=context_id,
                extensions=extensions,
                files=files,
                data=data,
                message_metadata=message_metadata,
            )
        )
        if metadata:
            request.metadata.CopyFrom(_struct(metadata))
        if push_notification_url or return_immediately:
            request.configuration.CopyFrom(
                SendMessageConfiguration(
                    task_push_notification_config=(
                        _push_config(push_notification_url, push_auth)
                        if push_notification_url
                        else None
                    ),
                    return_immediately=return_immediately,
                )
            )

        client = self._client(stream)
        return await record_stream(
            client.send_message(request, context=self._call_context(extensions))
        )

    async def get_task(self, task_id: str, *, history_length: Optional[int] = None) -> Task:
        """Read a task back from the server."""
        request = GetTaskRequest(id=task_id)
        if history_length is not None:
            request.history_length = history_length
        return await self._client(True).get_task(request)

    async def tasks_in_context(self, context_id: str) -> list[Task]:
        """Every task the server holds under one context.

        How a scenario tells "the request was refused" from "the request was
        refused after a task had already been opened for it": the refusal is
        what the caller sees either way, and this is what the server kept.
        """
        response = await self._client(True).list_tasks(ListTasksRequest(context_id=context_id))
        return list(response.tasks)

    async def cancel(self, task_id: str) -> Task:
        """Ask the server to cancel a task."""
        return await self._client(True).cancel_task(CancelTaskRequest(id=task_id))

    async def subscribe(self, task_id: str) -> list[Ev]:
        """Resubscribe to a task and record what the stream delivers.

        Reads the subscription to its end, so it answers for a task whose
        stream the server closes on its own - a settled task it replays, or a
        running one that finishes. A task that is waiting for input on a
        single-process deployment keeps the subscription open until something
        continues it, and that one is driven with ``subscribe_stream``.
        """
        return await record_stream(self.subscribe_stream(task_id))

    def subscribe_stream(self, task_id: str) -> AsyncIterator:
        """Raw resubscribe, for scenarios that read events as they arrive."""
        return self._client(True).subscribe(SubscribeToTaskRequest(id=task_id))

    async def rpc(
        self, method: str, params: Mapping[str, Any], *, headers: Optional[Mapping[str, str]] = None
    ) -> dict:
        """Call one JSON-RPC method by hand and return the body as it arrived.

        The typed client is the right instrument almost everywhere, and it is
        what every other method here uses. It has one blind spot: a JSON-RPC
        error reaches the caller as an ``A2AClientError`` carrying a rendered
        message, so the error object's ``data`` - where a server puts what it
        knows about the refusal - is gone by the time a scenario could read
        it. This posts to the same public endpoint, in the same envelope the
        client uses, and hands back the parsed response instead.

        Args:
            method: The A2A method name as the wire spells it, e.g.
                ``SubscribeToTask``.
            params: The method's parameters, in protobuf JSON form.
            headers: Headers to send besides ``A2A-Version``, such as
                ``A2A-Extensions``.

        Returns:
            The decoded JSON-RPC response - ``result`` or ``error``.
        """
        response = await self._http.post(
            self.agent_url,
            json={
                "jsonrpc": "2.0",
                "id": uuid.uuid4().hex,
                "method": method,
                "params": dict(params),
            },
            headers={A2A_VERSION_HEADER: A2A_VERSION, **(headers or {})},
        )
        response.raise_for_status()
        return response.json()

    async def rpc_v03(self, method: str, params: Mapping[str, Any]) -> dict:
        """Call one of A2A 0.3's methods by hand, as a 0.3 client calls it.

        A 0.3 client sends no ``A2A-Version`` header, which is how the server
        tells its calls from 1.0's; otherwise this is ``rpc``. The header is
        taken off the request explicitly: the typed clients built over the
        same HTTP client may have made it one of its defaults.
        """
        request = self._http.build_request(
            "POST",
            self.agent_url,
            json={
                "jsonrpc": "2.0",
                "id": uuid.uuid4().hex,
                "method": method,
                "params": dict(params),
            },
        )
        request.headers.pop(A2A_VERSION_HEADER, None)
        response = await self._http.send(request)
        response.raise_for_status()
        return response.json()

    def stream(
        self,
        text: str,
        *,
        metadata: Optional[Mapping[str, Any]] = None,
        push_notification_url: Optional[str] = None,
        **kwargs: Any,
    ) -> AsyncIterator:
        """Raw streaming send, for scenarios that read events as they arrive.

        ``metadata`` is the request's, keyed by extension URI;
        ``push_notification_url`` registers a webhook for the task, as
        :meth:`send` does; the rest is what ``build_message`` takes.
        """
        request = SendMessageRequest(message=self.build_message(text, **kwargs))
        if metadata:
            request.metadata.CopyFrom(_struct(metadata))
        if push_notification_url:
            request.configuration.CopyFrom(
                SendMessageConfiguration(task_push_notification_config=_push_config(push_notification_url, None))
            )
        return self._client(True).send_message(request)

    async def close(self) -> None:
        """Close both A2A clients and the HTTP connection."""
        for client in self._clients.values():
            await client.close()
        self._clients.clear()
        await self._http.aclose()

    async def __aenter__(self) -> "ScenarioClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()
