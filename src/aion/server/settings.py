"""Environment-based server configuration settings (log level, Logstash, storage, etc.)."""

from typing import Literal, Optional
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, field_validator

from aion.core.settings import PLATFORM_SUPPLIED, BaseEnvSettings
from aion.core.deployment import RuntimeIdentity
from aion.core.utils.env_settings import load_env_settings
from aion.core.utils.optional_deps import server_extras_hint

__all__ = ["AppSettings", "app_settings"]


class AppSettings(BaseEnvSettings):
    """Application configuration settings."""

    file_storage_backend: Optional[Literal["stub", "aion"]] = Field(
        default=None,
        alias="FILE_STORAGE_BACKEND",
        description=(
            "File storage backend for converting inline file parts - raw bytes or a "
            "data: URL - to URLs. When set, every inbound and outbound inline file "
            "part, JSX Cards included, is stored before anything persists it and "
            "replaced with a URL reference; an inbound file that cannot be stored "
            "rejects the request, an outbound one fails the task and is logged "
            "rather than falling back to base64. A file the framework keeps in its "
            "own state - a LangGraph checkpoint, an ADK session - is stored the same "
            "way and kept there by its address; a file the turn also sends out is stored once. "
            "Options: 'aion' (the Aion Files API; requires AION_CLIENT_ID and "
            "AION_CLIENT_SECRET, the server refuses to start without them), "
            "'stub' (development only: it keeps the files in the server process's memory "
            "under addresses that lead nowhere, and a restart loses them). "
            "Default: None (disabled, base64 passthrough)."
        )
    )

    push_notification_timeout_seconds: float = Field(
        default=5.0,
        alias="PUSH_NOTIFICATION_TIMEOUT_SECONDS",
        description=(
            "Read/write timeout for each attempt to deliver a push notification, in "
            "seconds; the default matches httpx's. A webhook receives a task's events "
            "one at a time, in order, and an attempt that times out is tried again, "
            "so a webhook that does not answer costs up to this much per attempt and "
            "holds back that webhook's later events of the task; the task's stream "
            "and answers do not wait for it. Raise it only for a receiver that is "
            "known to answer slowly. Connect timeout stays at 5s: an unreachable "
            "host should fail fast."
        )
    )

    encryption_key: Optional[str] = Field(
        default=None,
        alias="ENCRYPTION_KEY",
        description=(
            "Fernet keys used to encrypt sensitive data at rest, separated by "
            "commas. The first key encrypts; every key in the list decrypts, so a "
            "key can be rotated without losing what an older one encrypted: deploy "
            "`old,new`, then `new,old`, then `new` once nothing encrypted with "
            "`old` is needed. It is deliberately one setting for the deployment "
            "rather than one per subsystem: every consumer added later reads this "
            "same variable. Today it is applied to stored push-notification "
            "configurations, which carry the callback URL together with the "
            "credentials the receiver expects back — with no key set those "
            "credentials sit in the database as plaintext JSON. Each key must be a "
            "URL-safe base64-encoded 32-byte key; generate one with "
            "`python -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())\"`. Only persistent storage is "
            "affected — in-memory fallbacks persist nothing. Default: unset (data "
            "stored unencrypted)."
        )
    )

    shutdown_timeout: float = Field(
        default=25.0,
        gt=0,
        allow_inf_nan=False,
        alias="AION_SHUTDOWN_TIMEOUT",
        description=(
            "How long, in seconds, an agent process may take to stop. `aion serve` "
            "gives every agent this long after SIGINT or SIGTERM before it kills "
            "it, and the agent divides it among the steps of its shutdown: the "
            "executable extensions' running turns are asked to stop and given what is left "
            "after uvicorn's wait for open connections, the settlement of the "
            "tasks the shutdown interrupted and the rest of the cleanup (see "
            "`aion.server.shutdown`). Set it a few seconds below the stop "
            "timeout of the platform that runs the server - Kubernetes "
            "`terminationGracePeriodSeconds`, `docker stop -t` - so the server "
            "finishes its own shutdown before the platform kills it. Default: 25."
        ),
    )

    stale_task_timeout: float = Field(
        default=3600.0,
        ge=0,
        allow_inf_nan=False,
        alias="AION_STALE_TASK_TIMEOUT",
        description=(
            "How long, in seconds, a task may stay SUBMITTED or WORKING without a "
            "durable write before it counts as abandoned - the server running it "
            "died or hung. Every server of the agent settles such a task FAILED "
            "with `aion:settledReason=task_abandoned` (an executable extension's task also with "
            "the error code `task_abandoned`): a background sweep looks for them "
            "every minute, or more often for a small timeout, and a request the "
            "task stands in the way of settles it first. A task whose turn runs in "
            "the server's own process is never settled. Tasks waiting for input "
            "are never touched. Keep it above the longest a turn of the agent can "
            "go without writing a status or an artifact: a section of the streamed "
            "answer or of the thoughts is written when it ends, not with each "
            "chunk. 0 turns it off. Default: 3600."
        ),
    )

    require_invocation_auth: bool = Field(
        default=False,
        alias="AION_REQUIRE_INVOCATION_AUTH",
        description=(
            "Whether a server outside the Aion platform serves only requests "
            "carrying a verified Aion invocation token, refusing anonymous "
            "session tokens and the application's own authentication. Needs "
            "AION_CLIENT_ID. A server the platform hosts (DEPLOYMENT_ID set) "
            "always does, whatever this says."
        ),
    )

    public_url: Optional[str] = Field(
        default=None,
        alias="AION_PUBLIC_URL",
        description=(
            "Public address of the proxy that serves the agents, such as "
            "`https://agents.example.com`: an absolute http or https URL, optionally "
            "with a path prefix, without a query or fragment; a trailing slash is "
            "dropped. Each agent's card then gives clients its address behind that "
            "proxy, `<AION_PUBLIC_URL>/agents/<agent id>` with the id percent-encoded, "
            "in both of its interfaces. An agent is reachable from outside only "
            "through the proxy: the value always names the proxy, also for a server "
            "started without one. Default: unset, and the card gives the address the "
            "server listens on, `http://0.0.0.0:<port>`, which reaches the agent only "
            "from the same machine."
        ),
    )

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(
        description="Logging level to use.",
        alias="LOG_LEVEL",
        default="INFO"
    )

    docs_url: str = Field(
        default="https://docs.aion.to",
        description="Url to the documentation of Aion API.",
        alias="AION_DOCS_URL"
    )

    host_name: Optional[str] = Field(
        default=None,
        description=(
            "Name of the host this process runs on, supplied by the deployment. "
            "It identifies the instance in two places a person looks when "
            "something is wrong: the `host.name` field of every shipped log "
            "line, and the owner reported when a request arrives for a task "
            "another instance is already running. A container runtime's own "
            "HOSTNAME is deliberately not read - it is a random hash under "
            "plain Docker and a developer's machine name locally, and either "
            "would put a plausible but meaningless owner into shared state. "
            "Default: unset, which reads honestly as unknown."
        ),
        alias="HOST_NAME",
        json_schema_extra=PLATFORM_SUPPLIED,
    )

    version_id: Optional[str] = Field(
        default=None,
        description="Version ID used to identify deployment in Aion platform",
        alias="VERSION_ID",
        json_schema_extra=PLATFORM_SUPPLIED,
    )

    runtime_attempt_id: Optional[UUID] = Field(
        default=None,
        alias="AION_RUNTIME_ATTEMPT_ID",
        description=(
            "Control-plane identity for this exact hosted runtime input. "
            "Replicas share the attempt; a replacement input gets a new one. "
            "Default: unset, with no runtime identity proof emitted."
        ),
        json_schema_extra=PLATFORM_SUPPLIED,
    )

    deployment_id: Optional[str] = Field(
        default=None,
        description=(
            "Deployment ID supplied by the Aion control plane. Fallback for the "
            "aion.deployment.id log tag when request or agent framework trace baggage "
            "does not provide a deployment. This variable also identifies a hosted "
            "runtime for invocation authentication. Default: unset."
        ),
        alias="DEPLOYMENT_ID",
        json_schema_extra=PLATFORM_SUPPLIED,
    )

    organization_id: Optional[str] = Field(
        default=None,
        description=(
            "Organization that owns this deployment, supplied by the Aion control plane. "
            "Fallback for the aion.organization.id log tag when request or agent "
            "framework trace baggage does not provide an organization. Default: unset."
        ),
        alias="ORGANIZATION_ID",
        json_schema_extra=PLATFORM_SUPPLIED,
    )

    logstash_host: Optional[str] = Field(
        default=None,
        description="Logstash host to use.",
        alias="LOGSTASH_HOST",
        json_schema_extra=PLATFORM_SUPPLIED,
    )

    logstash_port: Optional[int] = Field(
        default=None,
        description="Logstash port to use.",
        alias="LOGSTASH_PORT",
        json_schema_extra=PLATFORM_SUPPLIED,
    )

    @field_validator("public_url")
    @classmethod
    def validate_public_url(cls, value: Optional[str]) -> Optional[str]:
        """Accepts only an absolute http(s) address, at startup rather than in a card.

        A relative or malformed value would otherwise reach every agent card,
        where a client finds out only when its first request goes nowhere.

        Args:
            value: The configured address, or None/empty when it is not set.

        Returns:
            The address without surrounding whitespace and trailing slashes, or
            None when it is not set.

        Raises:
            ValueError: If the address is not an absolute http(s) URL with a
                host, or carries a query or a fragment.
        """
        if not value or not value.strip():
            return None

        address = value.strip().rstrip("/")
        try:
            parts = urlsplit(address)
            # Reading the port is what rejects one that is not a number.
            parts.port
        except ValueError:
            parts = None
        if parts is None or parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(
                "AION_PUBLIC_URL must be an absolute http or https address of the "
                "proxy, such as https://agents.example.com"
            )
        if parts.query or parts.fragment or address.endswith(("?", "#")):
            raise ValueError(
                "AION_PUBLIC_URL must not carry a query or a fragment: the agent "
                "path is appended to it"
            )
        return address

    @field_validator("encryption_key")
    @classmethod
    def validate_encryption_key(cls, value: Optional[str]) -> Optional[str]:
        """Rejects a key Fernet cannot use, at startup rather than at first write.

        A key is otherwise only exercised when a store that uses it is built,
        and a truncated or non-base64 value surfaces there as a bare
        ``ValueError`` raised from inside the A2A SDK, naming neither the
        variable nor the expected format.

        Args:
            value: The configured comma-separated keys, or None/empty when
                encryption is off.

        Returns:
            The keys joined by commas without surrounding whitespace, or None
            when encryption is off.

        Raises:
            ValueError: If an entry is empty or unusable, or if the optional
                cryptography dependency the keys need is not installed.
        """
        if not value or not value.strip():
            return None

        try:
            from cryptography.fernet import Fernet
        except ImportError as error:
            raise ValueError(
                "ENCRYPTION_KEY is set but the 'cryptography' package that "
                "reads it is not installed.\n" + server_extras_hint()
            ) from error

        keys = [key.strip() for key in value.split(",")]
        for position, key in enumerate(keys, start=1):
            if not key:
                raise ValueError(
                    f"ENCRYPTION_KEY entry {position} is empty. Separate keys with "
                    "single commas, the encrypting key first."
                )
            try:
                Fernet(key.encode("utf-8"))
            except Exception as error:
                raise ValueError(
                    f"ENCRYPTION_KEY entry {position} must be a URL-safe "
                    "base64-encoded 32-byte key. Generate one with: python -c "
                    "\"from cryptography.fernet import Fernet; "
                    "print(Fernet.generate_key().decode())\""
                ) from error

        return ",".join(keys)

    @property
    def encryption_keys(self) -> tuple[str, ...]:
        """The configured encryption keys, the encrypting key first; empty when off."""
        if not self.encryption_key:
            return ()
        return tuple(self.encryption_key.split(","))

    @property
    def is_logstash_configured(self) -> bool:
        """Return True when both LOGSTASH_HOST and LOGSTASH_PORT are set."""
        return bool(self.logstash_host and self.logstash_port)

    def runtime_identity(self) -> Optional[RuntimeIdentity]:
        """Capture identity after VERSION_ID preparation and before serving.

        Returns:
            Immutable identity when an attempt is configured, otherwise None.
            A configured attempt requires a valid Version UUID.
        """
        if self.runtime_attempt_id is None:
            return None
        return RuntimeIdentity(
            version_id=self.version_id,
            runtime_attempt_id=self.runtime_attempt_id,
        )


app_settings = load_env_settings(AppSettings)
