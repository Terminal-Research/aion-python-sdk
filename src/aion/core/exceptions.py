"""The exceptions this SDK raises, and where they are defined.

Every exception the SDK raises on its own behalf descends from
:class:`AionError`, so ``except AionError`` catches anything that came out of
Aion code rather than out of a library underneath it.

Which of them live *here* is a narrower question, and the answer is
audience-based:

* **Public** — the ones an agent author or a caller of ``aion.api`` catches
  from their own code. They belong in this module, so there is one documented
  import path to name in an ``except`` clause.
* **Internal** — the ones the server, the proxy and the CLI raise at each
  other. They stay in the module that raises them, next to the code whose
  behaviour they describe, and subclass :class:`AionError` so the root still
  holds.

Two rules keep the change from breaking callers who never asked for a
hierarchy:

* An exception that used to be an ``ImportError`` or a ``RuntimeError`` keeps
  that base as its second one — ``class X(AionError, ImportError)`` — because
  ``except ImportError`` around SDK code was correct before and stays correct.
  ``NoAdapterFoundError(AdapterError, ValueError)`` in ``aion.server.agent``
  is the same move for the same reason.
* Errors that belong to the A2A protocol rather than to Aion — ``A2AError``
  subclasses such as ``AuthenticationRequired`` — are outside this hierarchy. They
  are a2a-sdk's vocabulary, and a client catching them is catching a protocol
  error, not an SDK one.

An error that fails an agent's task can say why to whoever reads the task:
:attr:`AionError.public_reason` is that sentence, written so a caller may read
it, and ``None`` when the error's own text is internal detail.
:class:`TaskFailedError` is the one an agent raises to fail its task with a
reason of its own.

``aion`` is a namespace package with no ``__init__.py`` (a second distribution
shares the namespace — see ``scripts/packaging/check.py``), so a top-level
``aion.exceptions`` facade is not available. ``aion.core`` is the layer
everything else already imports, which makes this the one place a common root
can live.
"""

from pathlib import Path
from typing import Optional, TypedDict, Unpack

__all__ = [
    "AionError",
    "PublicUrlUnavailableError",
    "TaskFailedError",
    "MissingOptionalDependency",
    "ConfigurationError",
    "AgentCodeError",
    "AionAuthenticationError",
    "AionCredentialsNotConfiguredError",
    "AionCredentialsRejectedError",
    "AionTokenUnavailableError",
    "AionFileValidationError",
    "AionTranscriptionFileError",
    "AionMediaDownloadError",
    "AionMediaStreamClosedError",
    "AionSpeechStreamClosedError",
    "AionModelPrincipalError",
    "AionImageError",
    "AionVideoWaitTimeout",
    "InvalidPrincipalError",
    "AionCapabilityResolutionError",
    "AionDaemonIdentityRequired",
    "ExtensionRejection",
    "ConversationUnavailableError",
    "ModelFileError",
    "ModelFileForbiddenError",
    "ModelFileRemovedError",
    "ModelFileTooLargeError",
    "ConversationFileError",
    "ConversationFileTooLargeError",
    "ConversationFileForbiddenError",
    "ConversationFileRemovedError",
    "ConversationFileUnavailableError",
]


class AionError(Exception):
    """Root of every exception the SDK raises on its own behalf."""

    @property
    def public_reason(self) -> Optional[str]:
        """Why this error failed a task, in words the task's caller may read.

        When an agent's turn ends on this error, the server puts the sentence
        on the task's FAILED status, where the stream, the unary answer and a
        later ``tasks/get`` all show it. ``None`` - the default - keeps the
        error's text out of the task: it names paths, hosts or identities
        the caller has no business seeing, and the task fails with a generic
        sentence instead.
        """
        return None


class AionCapabilityResolutionError(AionError):
    """A nearest lookup failed or a pending tool needs a fresh model decision."""


class AionVideoWaitTimeout(AionError, TimeoutError):
    """Local waiting ended. Resume the existing job using polling_url."""

    def __init__(self, polling_url: str) -> None:
        self.polling_url = polling_url
        super().__init__("Video wait timed out. Resume the job with its polling URL.")


class AionImageError(AionError):
    """Image generation failed or returned an incomplete or invalid response.

    Images yielded before this error remain available to the caller. Do not
    retry an ambiguous paid request automatically: it can create another charge.
    """


class TaskFailedError(AionError):
    """Raise from an agent to fail its task with a reason the caller reads.

    The reason becomes the message of the task's FAILED status as it is
    written, so it is for the agent's caller: what went wrong in their terms,
    and what to do about it, without internal detail. The turn ends there;
    what the agent sent before raising has already been delivered. Raised
    from a framework callback or tool, it may reach the server wrapped by the
    framework - the server looks for it along the chain of causes.

    Example:
        from aion.core.exceptions import TaskFailedError

        async def forecast(state):
            if not weather_service.available():
                raise TaskFailedError("The weather service is unavailable; try again in a few minutes.")

    Args:
        reason: The sentence the task's caller reads.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason

    @property
    def public_reason(self) -> str:
        """The reason the agent gave, as it gave it."""
        return self.reason


class ExtensionRejection(AionError):
    """Raise from an executor's turn to refuse its request.

    Raised before the turn yields anything: the server closes the task
    ``REJECTED``, and a task of an executable extension carries the
    refusal's ``code``, message and ``retryable`` in the extension's error
    shape (``aion.core.a2a.errors``).

    Args:
        code: Stable machine-readable name of the refusal, such as
            ``invalid_payload``; never empty.
        message: Why, in words the caller may read.
        retryable: Whether repeating the same request can succeed.
    """

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        if not code:
            raise ValueError("an extension rejection needs a code")
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable

    @property
    def public_reason(self) -> str:
        """The refusal's message, written for the caller."""
        return self.message


class InvalidPrincipalError(AionError, ValueError):
    """A caller ID is not canonical; successful parsing would not authenticate it."""


class MissingOptionalDependency(AionError, ImportError):
    """An optional extra of this distribution is not installed.

    Also an ``ImportError``: it is raised in place of the ``ModuleNotFoundError``
    that would otherwise escape an optional import, and callers who guard SDK
    imports with ``except ImportError`` keep working. The guards in
    ``aion.server`` and ``aion.proxy`` catch this class specifically, to tell an
    uninstalled extra from a broken installation.

    See ``aion.core.utils.optional_deps`` for that distinction and for the
    factories that build these errors with an install command in the message.
    """


class PublicUrlUnavailableError(AionError):
    """The running agent cannot supply the requested public address."""


class ConfigurationError(AionError):
    """Custom exception for configuration errors with readable messages."""

    def __init__(self, message: str, details: Optional[str] = None, file_path: Optional[Path] = None):
        self.message = message
        self.details = details
        self.file_path = file_path

        full_message = message
        if file_path:
            full_message = f"Configuration error in {file_path}: {message}"
        if details:
            full_message += f"\nDetails: {details}"

        super().__init__(full_message)


class AgentCodeError(AionError):
    """The agent's own code raised while the server loaded it.

    The message says which file or module was being imported and what it
    raised. The cause is the agent's exception: its traceback, which ends in
    the agent's code, is the one worth reading, rather than the server's
    frames that ran it.
    """


class AionAuthenticationError(AionError):
    """Authentication related errors.

    Args:
        message (str): Human readable description of the failure.
        status_code (Optional[int]): HTTP status returned by the auth endpoint
            when the error originated from a response, ``None`` otherwise.
            Callers use this to tell rejected credentials (401) apart from
            failures that are worth retrying.
    """

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code

    @property
    def public_reason(self) -> str:
        """That the agent could not authenticate, without the endpoint's answer."""
        return "The agent could not authenticate with the Aion platform."


class AionCredentialsNotConfiguredError(AionAuthenticationError):
    """The deployment has no configured client ID and secret to exchange."""

    @property
    def public_reason(self) -> str:
        return "The agent's Aion client credentials are not configured."


class AionCredentialsRejectedError(AionAuthenticationError):
    """The Aion token endpoint rejected the deployment's client credentials."""

    def __init__(self, endpoint: str) -> None:
        super().__init__(
            f"{endpoint} rejected the client credentials (HTTP 401). "
            "Check AION_CLIENT_ID and AION_CLIENT_SECRET.", status_code=401)

    @property
    def public_reason(self) -> str:
        return "Aion rejected the agent's client credentials."


class AionTokenUnavailableError(AionAuthenticationError):
    """A temporary failure prevented Aion from issuing an access token."""

    @property
    def public_reason(self) -> str:
        """A retry instruction safe to share with the agent's caller."""
        return "The agent could not obtain an Aion access token. Try again later."


class AionDaemonIdentityRequired(ConfigurationError):
    """A callback needs an explicitly assigned daemon, not different credentials.

    Repair the deployment or agent environment's Identity tab. Retrying or
    selecting the reported caller as executor cannot repair this configuration.
    The message names the resource Aion reports as missing the daemon, such as
    the deployment and its id, when the response carries it.

    Args:
        resource_type: Kind of resource that needs a daemon, as Aion reports it.
        resource_id: Id of that resource.
    """

    code = "daemon_identity_required"
    retryable = False

    @property
    def public_reason(self) -> str:
        """What is missing and where it is fixed, naming the kind of resource but not its id."""
        resource = self.resource_type or "deployment"
        return (
            f"The agent has no daemon identity assigned to its {resource}; "
            "an administrator assigns one in its Identity tab."
        )

    def __init__(self, resource_type: str | None = None, resource_id: str | None = None):
        self.resource_type = resource_type
        self.resource_id = resource_id
        resource = " ".join(part for part in (resource_type, resource_id) if part)
        target = f" to {resource}" if resource else ""
        super().__init__(
            f"Assign a daemon identity{target} in the deployment or agent environment's "
            "Identity tab before making this callback (daemon_identity_required)."
        )


class AionFileValidationError(AionError, ValueError):
    """Invalid file arguments rejected before sending a Files or model request.

    Also a ValueError so callers that already catch invalid argument errors
    continue to work while SDK-wide handlers can catch AionError.
    """


class AionMediaDownloadError(AionError):
    """A signed or protected media GET returned an HTTP error.

    Attributes:
        status_code: HTTP response status.
        code: Aion error code when supplied.
        message: Service explanation or a generic fallback.
        retry_after: Raw Retry-After header, if present.
    """

    def __init__(self, status_code: int, code: str | None, message: str, retry_after: str | None) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retry_after = retry_after
        super().__init__(f"Media download failed (HTTP {status_code}): {message}")


class AionMediaStreamClosedError(AionError, RuntimeError):
    """The media stream can only be read inside its context."""


class AionSpeechStreamClosedError(AionMediaStreamClosedError):
    """A read was attempted after leaving the speech synthesis context."""


class AionTranscriptionFileError(AionError):
    """Aion rejected the file reference supplied to transcription.

    Attributes:
        file_id: The requested file.
        version_id: The requested version, or None for the latest version.
        status_code: The HTTP response status.
        code: The service's machine-readable code, when supplied.
        message: The explanation returned by the service.
    """

    def __init__(self, file_id: str, version_id: str | None, status_code: int,
                 code: str | None, message: str) -> None:
        self.file_id = file_id
        self.version_id = version_id
        self.status_code = status_code
        self.code = code
        self.message = message
        version = f" version {version_id}" if version_id else ""
        super().__init__(f"Transcription file {file_id}{version} (HTTP {status_code}): {message}")


class AionModelPrincipalError(AionAuthenticationError):
    """A model call has no principal the model service will run work for.

    Used when normalizing ordinary GraphQL model principal arguments. SDK
    callbacks instead use typed request-local attribution; a missing assigned
    executor is reported by AionDaemonIdentityRequired after backend resolution.

    Args:
        message: What is missing and where it is fixed.
        selector: Principal selector the runtime context resolved to, when it
            resolved to one the model service does not accept. ``None`` when
            no selector was resolved at all.
    """

    def __init__(self, message: str, selector: Optional[str] = None) -> None:
        super().__init__(message)
        self.selector = selector

    @property
    def public_reason(self) -> str:
        """That the model call has no principal, without the selector it resolved to."""
        return "The agent's model call has no principal the Aion model service will run work for."


class ConversationUnavailableError(AionError):
    """No turn is running here, so there is no conversation to read.

    ``aion.core.agent.conversation`` reads the conversation the server
    installs for the turn it runs; outside a turn - a unit test, a graph run
    without ``aion serve`` - nothing is installed.
    ``conversation.is_available()`` asks first, and
    ``aion.core.agent.testing`` installs a conversation for a test.
    """


class FileErrorDetails(TypedDict, total=False):
    """Metadata reported by Files or supplied by the stored reference."""

    file_id: str | None
    version_id: str | None
    status_code: int | None
    code: str | None


class ModelFileError(TaskFailedError):
    """An attachment could not be sent. The public task reason is safe for the caller."""

    public_reason = "An attachment could not be read. Please try again or provide a new copy."

    def __init__(self, reason: str, *, label: str, media_type: str | None = None,
                 **details: Unpack[FileErrorDetails]) -> None:
        super().__init__(reason)
        self.label = label
        self.media_type = media_type
        self.file_id = details.get("file_id")
        self.version_id = details.get("version_id")
        self.status_code = details.get("status_code")
        self.code = details.get("code")

    def __str__(self) -> str:
        details = (("file", self.file_id), ("version", self.version_id), ("HTTP", self.status_code),
                   ("code", self.code), ("media type", self.media_type))
        description = ", ".join(f"{key} {value}" for key, value in details if value is not None)
        return f"{self.reason} ({description})" if description else self.reason


class ModelFileTooLargeError(ModelFileError):
    """The attachment exceeds the SDK byte limit or a limit reported by a file service."""

    public_reason = "An attachment is too large to send to the model. Please provide a smaller file."

    def __init__(self, label: str, limit: int | None, *, media_type: str | None = None,
                 **details: Unpack[FileErrorDetails]) -> None:
        allowed = f"the {limit} bytes a model request may carry" if limit is not None else "the service limit"
        super().__init__(f"File {label!r} is larger than {allowed}.", label=label, media_type=media_type, **details)
        self.limit = limit


class ModelFileForbiddenError(ModelFileError):
    """Files denied access to an attachment for this sender."""

    public_reason = "You do not have access to an attachment required for this request."

    def __init__(self, label: str, *, media_type: str | None = None, **details: Unpack[FileErrorDetails]) -> None:
        super().__init__(f"File {label!r} is not available to this sender. It could not be sent to the model.",
                         label=label, media_type=media_type, **details)


class ModelFileRemovedError(ModelFileError):
    """An attachment or its selected version has expired or been removed."""

    public_reason = "An attachment is no longer available. Please provide a new copy."

    def __init__(self, label: str, *, media_type: str | None = None, **details: Unpack[FileErrorDetails]) -> None:
        super().__init__(f"File {label!r} is no longer available. It could not be sent to the model.",
                         label=label, media_type=media_type, **details)


class ConversationFileError(AionError):
    """A file of the conversation could not be read.

    Raised by ``ConversationFile.read`` and ``ArtifactVersion.read``: the
    address answered with an error, the address is not one the SDK fetches,
    the file is larger than the caller allowed
    (:class:`ConversationFileTooLargeError`), the storage service does not
    make a stored file available to the turn's sender
    (:class:`ConversationFileForbiddenError`), a stored file is no longer
    stored (:class:`ConversationFileRemovedError`), or no link to a stored
    file could be issued now (:class:`ConversationFileUnavailableError`).

    Args:
        message: What could not be read and why.
        status_code: The HTTP status the address answered with, when it
            answered.
    """

    def __init__(self, message: str, **details: Unpack[FileErrorDetails]) -> None:
        super().__init__(message)
        self.file_id = details.get("file_id")
        self.version_id = details.get("version_id")
        self.status_code = details.get("status_code")
        self.code = details.get("code")


class ConversationFileTooLargeError(ConversationFileError):
    """A file of the conversation is larger than the caller allowed.

    Raised where :class:`ConversationFileError` is, when a read reaches its
    ``max_bytes``: the file is not taken at all.

    Args:
        label: How the message names the file.
        max_bytes: The local byte limit, or None when the service reported its own limit.
    """

    def __init__(self, label: str, max_bytes: int | None, **details: Unpack[FileErrorDetails]) -> None:
        limit = f"the {max_bytes} bytes this read allows" if max_bytes is not None else "the service limit"
        super().__init__(f"File {label!r} is larger than {limit}.", **details)
        self.max_bytes = max_bytes


class ConversationFileForbiddenError(ConversationFileError):
    """A stored file of the conversation is not available to the sender of the turn.

    The storage service denied a protected content read or a request for a
    download link. Membership in a conversation alone gives no file access.

    Args:
        label: How the message names the file.
        media_type: The file's media type, when the part names one.
    """

    def __init__(self, label: str, media_type: Optional[str] = None, **details: Unpack[FileErrorDetails]) -> None:
        described = f"File {label!r} ({media_type})" if media_type else f"File {label!r}"
        super().__init__(f"{described} is not available to this sender.", **details)
        self.media_type = media_type


class ConversationFileRemovedError(ConversationFileError):
    """A stored file of the conversation is no longer stored.

    The storage service keeps a file until its retention deadline, which the
    file's part records (``StoredFile.retention_expires_at``); the SDK stores
    the files of a conversation for 30 days from their upload. A file is
    known to be removed when that deadline has passed - known without asking
    the storage service - or when the storage service answers that the file
    or its version no longer exists. Raised by ``ConversationFile.read`` and
    ``ConversationFile.link`` and by the conversation's ``read_file``,
    ``read_file_at`` and ``file_link``.
    The message names the file only, never its address or a link to it.

    Args:
        label: How the message names the file.
        media_type: The file's media type, when the part names one.
    """

    def __init__(self, label: str, media_type: Optional[str] = None, **details: Unpack[FileErrorDetails]) -> None:
        described = f"File {label!r} ({media_type})" if media_type else f"File {label!r}"
        super().__init__(f"{described} is no longer available.", **details)
        self.media_type = media_type


class ConversationFileUnavailableError(ConversationFileError):
    """A temporary failure prevented a protected file read or link request.

    Args:
        label: How the message names the file.
        media_type: The file's media type, when the part names one.
        direct_read: The failure occurred while retrieving the content.
        reason: An explanation safe to show the reader, if more specific.
    """

    def __init__(self, label: str, media_type: Optional[str] = None, *,
                 direct_read: bool = False, reason: Optional[str] = None, **details: Unpack[FileErrorDetails]) -> None:
        described = f"File {label!r} ({media_type})" if media_type else f"File {label!r}"
        if reason is None:
            reason = "the storage service is unavailable" if direct_read else "no download link could be issued for it"
        super().__init__(f"{described} cannot be read now: {reason}. Try again later.", **details)
        self.media_type = media_type
