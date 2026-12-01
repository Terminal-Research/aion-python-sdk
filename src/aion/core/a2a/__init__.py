"""Core A2A package — base model, enums, artifact builders, and extension types.

Re-exports all A2A types used across the SDK from a single stable import path.
"""

from a2a._base import A2ABaseModel

from .artifacts import data_artifact, file_artifact, text_artifact, url_artifact

from .content import answer_text, conversation_messages, data_of, file_parts, text_of

from .files import STORED_FILE_KEY, ConversationFile, StoredFile, files_of

from .reply import (
    INTERRUPT_ID_KEY,
    RESPONSE_SCHEMA_KEY,
    Reply,
    ReplyError,
    named_question_id,
    question_metadata,
    reply_of,
)

from .states import (
    ACTIVE_TASK_STATES,
    INTERRUPT_TASK_STATES,
    TERMINAL_TASK_STATES,
    UNFINISHED_TASK_STATES,
)

from .metadata import (
    PLATFORM_METADATA_PREFIX,
    PLATFORM_METADATA_PREFIXES,
    agent_metadata,
    is_platform_metadata_key,
)

from .enums import (
    A2AEventType,
    A2AMetadataKey,
    ArtifactId,
    ArtifactName,
    MessageType,
)

from .models import (
    A2AInbox,
    A2AManifest,
    A2AOutbox,
    ContextArtifact,
    ContextSummary,
    ContextSummaryList,
    ContextView,
    DeleteContextResult,
)

from .request import (
    DeleteContextRequest,
    GetContextRequest,
    GetContextsRequest,
)

from .request_params import (
    CONTEXT_PAGE_DEFAULT,
    CONTEXT_PAGE_MAX,
    DeleteContextParams,
    GetContextParams,
    GetContextsParams,
)

from .response import (
    DeleteContextSuccessResponse,
    GetContextSuccessResponse,
    GetContextsSuccessResponse,
)

from .method_extensions import (
    AION_JSONRPC_METHOD_EXTENSION_BINDINGS,
    AionJsonRpcMethodExtensionBinding,
)

from .extensions.cards import CardActionEventPayload
from .extensions.cron import CronExtensionV1
from .extensions.welcome_message import WelcomeRequestPayload
from .extensions.distribution import (
    Behavior,
    Distribution,
    DistributionExtensionV1,
    NoticePayload,
    extract_distribution_notices,
    Environment,
    Identity,
    PrincipalIdentity,
    ServiceIdentity,
)
from .extensions.event import EventMessageMetadataV1, EventPartMetadataV1
from .extensions.messaging import (
    CommandEventPayload,
    FileActionPayload,
    MessageActionPayload,
    MessageActionTrajectory,
    MessageEventPayload,
    MessageEventTrajectory,
    ReactionActionPayload,
    ReactionEventPayload,
    SourceSystemEventPayload,
)
from .extensions.traceability import TraceStateEntry, TraceabilityExtensionV1
