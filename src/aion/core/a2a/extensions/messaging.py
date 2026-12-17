"""A2A extension models for message events and actions.

Defines payload models for message-based events (messages, reactions, commands),
and action payloads for routing message responses through distribution channels.
"""

from datetime import datetime, timedelta
from typing import Any, ClassVar, Dict, Literal, Optional

from a2a.types import Artifact, Part
from google.protobuf import json_format, struct_pb2
from google.protobuf.json_format import MessageToDict
from pydantic import Field, StrictBool, field_validator

from aion.core.a2a import A2ABaseModel
from aion.core.constants.a2a import (
    COMMAND_EVENT_PAYLOAD_SCHEMA_V1,
    COMMAND_EVENT_TYPE_V1,
    FILE_ACTION_PAYLOAD_SCHEMA_V1,
    MESSAGE_ACTION_PAYLOAD_SCHEMA_V1,
    MESSAGING_EXTENSION_URI_V1,
    MESSAGE_EVENT_PAYLOAD_SCHEMA_V1,
    MESSAGE_EVENT_TYPE_V1,
    REACTION_EVENT_PAYLOAD_SCHEMA_V1,
    REACTION_EVENT_TYPE_V1,
)

__all__ = [
    "MessageEventTrajectory",
    "MessageActionTrajectory",
    "MessageEventPayload",
    "ReactionEventPayload",
    "CommandEventPayload",
    "SourceSystemEventPayload",
    "MessageActionPayload",
    "FileActionPayload",
    "ReactionActionPayload",
]

MessageEventTrajectory = Literal["direct-message", "reply", "conversation", "timeline"]
MessageActionTrajectory = MessageEventTrajectory


class MessageEventPayload(A2ABaseModel):
    """Normalized inbound message context.

    ``parent_context_id`` represents context hierarchy, while
    ``reply_to_message_id`` represents a direct source-message reference. The
    fields are independent and may appear together or separately.

    A reply in a one-to-one conversation can have ``trajectory="reply"``
    and ``direct=True``. A mention refers to the receiving account in the
    current authored message. Either flag can be unknown (``None``).
    """

    SCHEMA_URI: ClassVar[str] = MESSAGE_EVENT_PAYLOAD_SCHEMA_V1
    EVENT_TYPE: ClassVar[str] = MESSAGE_EVENT_TYPE_V1

    user_id: str = Field(description="Sender identifier on the source network.")
    context_id: str = Field(description="Source-network conversation, room, or thread id.")
    message_id: str = Field(description="Source-network message id.")
    trajectory: MessageEventTrajectory = Field(
        description=(
            "Routing context for the message: direct-message, reply, conversation, or timeline."
        ),
    )
    parent_context_id: Optional[str] = Field(
        default=None,
        description="Parent context id when nested threads are used.",
    )
    reply_to_message_id: Optional[str] = Field(
        default=None,
        description="Source-network message directly referenced by this message.",
    )
    mention: StrictBool | None = Field(
        default=None,
        description="Whether the sender explicitly mentioned the receiving account.",
    )
    direct: StrictBool | None = Field(
        default=None,
        description="Whether this is a one-to-one conversation with the receiving account.",
    )


class ReactionEventPayload(A2ABaseModel):
    """Reaction or emoji-style activity applied to an existing message."""

    SCHEMA_URI: ClassVar[str] = REACTION_EVENT_PAYLOAD_SCHEMA_V1
    EVENT_TYPE: ClassVar[str] = REACTION_EVENT_TYPE_V1

    user_id: str = Field(description="Actor who added or removed the reaction.")
    context_id: str = Field(description="Source-network conversation, room, or thread id.")
    message_id: str = Field(description="Target message id on the source network.")
    reaction_key: str = Field(description="Provider-stable reaction identifier.")
    action: str = Field(description="Reaction transition: 'added' or 'removed'.")
    display_value: Optional[str] = Field(
        default=None,
        description="Human-readable emoji or provider label when available.",
    )
    is_custom: Optional[bool] = Field(
        default=None,
        description="Whether the reaction is provider-specific rather than a standard emoji.",
    )
    parent_context_id: Optional[str] = Field(
        default=None,
        description="Parent context id when nested threads are used.",
    )


class CommandEventPayload(A2ABaseModel):
    """Command-style invocation sent through a messaging provider (slash commands, app commands)."""

    SCHEMA_URI: ClassVar[str] = COMMAND_EVENT_PAYLOAD_SCHEMA_V1
    EVENT_TYPE: ClassVar[str] = COMMAND_EVENT_TYPE_V1

    user_id: str = Field(description="Actor who invoked the command.")
    context_id: str = Field(description="Room, channel, thread, or DM context where the command ran.")
    command: str = Field(description="Provider-visible command token, e.g. '/deploy'.")
    arguments: Optional[str] = Field(
        default=None,
        description="Raw argument string supplied after the command token.",
    )
    invocation_id: Optional[str] = Field(
        default=None,
        description="Provider-native command invocation id when available.",
    )
    parent_context_id: Optional[str] = Field(
        default=None,
        description="Parent context id when nested threads are used.",
    )


class SourceSystemEventPayload(A2ABaseModel):
    """Complete parsed provider event preserved for downstream inspection."""

    provider: str = Field(description="Source provider name, e.g. 'slack' or 'telegram'.")
    event: Dict[str, Any] = Field(
        description="Complete semantic JSON event, including unknown provider fields.",
    )


class MessageActionPayload(A2ABaseModel):
    """Routing target for an outbound message or artifact sent to a distribution.

    It travels as one data part beside the content it routes (:meth:`to_part`),
    and the message or artifact declares the messaging extension.
    """

    SCHEMA_URI: ClassVar[str] = MESSAGE_ACTION_PAYLOAD_SCHEMA_V1

    trajectory: MessageActionTrajectory = Field(
        description=(
            "Target delivery mode: direct-message, reply, conversation, or timeline."
        ),
    )
    context_id: str = Field(description="Target conversation, thread, or channel context.")
    parent_context_id: Optional[str] = Field(
        default=None,
        description="Immediate parent when the target context is nested.",
    )
    user_id: Optional[str] = Field(
        default=None,
        description="Target user id; required when trajectory is 'direct-message'.",
    )
    reply_to_message_id: Optional[str] = Field(
        default=None,
        description="Provider message id being replied to; required when trajectory is 'reply'.",
    )

    def to_part(self) -> Part:
        """The data part that carries this target, its schema marked in the part's metadata."""
        value = struct_pb2.Value()
        json_format.ParseDict(self.model_dump(by_alias=True, exclude_none=True), value)
        return Part(data=value, metadata={MESSAGING_EXTENSION_URI_V1: {"schema": self.SCHEMA_URI}})

    @classmethod
    def is_part(cls, part: Part) -> bool:
        """Whether ``part`` is a routing target rather than content."""
        if not part.HasField("metadata"):
            return False
        marker = MessageToDict(part.metadata).get(MESSAGING_EXTENSION_URI_V1)
        return isinstance(marker, dict) and marker.get("schema") == cls.SCHEMA_URI

    def route(self, artifact: Artifact) -> Artifact:
        """A copy of ``artifact`` that carries this target: its part added, the extension declared."""
        routed = Artifact()
        routed.CopyFrom(artifact)
        routed.parts.append(self.to_part())
        if MESSAGING_EXTENSION_URI_V1 not in routed.extensions:
            routed.extensions.append(MESSAGING_EXTENSION_URI_V1)
        return routed


class FileActionPayload(A2ABaseModel):
    """Initial retention requested for one outbound inline file part.

    The storage provider's default applies only without this action. An action
    with an omitted or None retention deadline requests indefinite storage.
    This action does not renew an existing URL or grant authority over a File.
    """

    SCHEMA_URI: ClassVar[str] = FILE_ACTION_PAYLOAD_SCHEMA_V1

    retention_expires_at: Optional[datetime] = Field(
        default=None,
        description="Absolute UTC deadline. Omitted or null requests indefinite storage.",
    )

    @field_validator("retention_expires_at", mode="before")
    @classmethod
    def validate_utc_input(cls, value: Any) -> Any:
        """Accept explicit null, UTC datetimes, or UTC-Z wire timestamps."""
        if value is None or isinstance(value, str) and value.endswith("Z"):
            return value
        if isinstance(value, datetime) and value.utcoffset() == timedelta(0):
            return value
        raise ValueError("File retention timestamps must use UTC (Z)")

    def to_metadata(self) -> dict[str, Any]:
        """Return file-part metadata without losing explicit null.

        Returns:
            The Messaging extension object with the exact schema and only
            the fields explicitly supplied by the agent.
        """
        return {MESSAGING_EXTENSION_URI_V1: {
            "schema": self.SCHEMA_URI,
            **self.model_dump(mode="json", by_alias=True, exclude_unset=True),
        }}


class ReactionActionPayload(A2ABaseModel):
    """Instructs a distribution to add or remove a reaction on an existing provider message."""

    context_id: str = Field(description="Target conversation, thread, or channel context.")
    message_id: str = Field(description="Provider message id to react to.")
    reaction_key: str = Field(
        description="Provider-stable reaction identifier, e.g. 'thumbsup' or 'heart'.",
    )
    operation: Literal["add", "remove"] = Field(description="Reaction action: 'add' or 'remove'.")
    display_value: Optional[str] = Field(
        default=None,
        description="Human-readable emoji or label, e.g. ':thumbsup:'.",
    )
