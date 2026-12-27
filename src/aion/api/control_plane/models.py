"""Typed Aion control-plane addressing models."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import quote, unquote, urlsplit

if TYPE_CHECKING:
    from aion.core.runtime.context.models import AionRuntimeContext
    from aion.api.gql.generated.graphql_client.input_types import (
        CapabilitySubjectGQLInput,
    )

AION_PRINCIPAL_SELECTOR_HEADER = "Aion-Principal-Selector"
"""HTTP header used to supply an effective Aion principal selector."""

AION_METATOOLS_MCP_CAPABILITY_KEY = "mcp.aion.metatools"
"""Concrete key for the built-in subjectless Aion metatools MCP server."""

AION_RESOURCE_URI_SCHEME = "aion"
"""URI scheme used for abstract Aion resource references."""


class PrincipalSelectorKind(str, Enum):
    """Supported effective-principal selector kinds."""

    AGENT_ENVIRONMENT = "agent/environment"
    AGENT_IDENTITY = "agent/identity"
    AGENT_AT_NAME = "agent/identity/name"


class CapabilitySubjectKind(str, Enum):
    """Supported capability subject address kinds."""

    DEPLOYMENT = "deployment"
    DISTRIBUTION = "distribution"
    ENVIRONMENT = "environment"
    AGENT_IDENTITY = "agent-identity"
    AGENT_AT_NAME = "agent-at-name"


class CapabilitySubjectSource(str, Enum):
    """Runtime-context source used to derive a capability subject."""

    ACTIVE_ENVIRONMENT = "active-environment"
    INCOMING_DISTRIBUTION = "incoming-distribution"
    PRINCIPAL_IDENTITY = "principal-identity"


class CapabilityKind(str, Enum):
    """Control-plane capability surface kinds.

    The enum values mirror the backend ``Capability.Kind`` values. The route
    segment is exposed separately because HTTP paths use protocol-oriented
    lower-case nouns such as ``mcp`` and ``a2a``.
    """

    MCP_SERVER = "McpServer"
    A2A_ENDPOINT = "A2AEndpoint"
    EVENT_EMITTER = "EventEmitter"

    @property
    def route_segment(self) -> str:
        """Return the HTTP route segment convention for this kind.

        Returns:
            The route segment used by control-plane URL builders.

        Raises:
            ValueError: If the capability kind is not addressable as an HTTP
                ingress endpoint.
        """
        if self == CapabilityKind.MCP_SERVER:
            return "mcp"
        if self == CapabilityKind.A2A_ENDPOINT:
            return "a2a"
        raise ValueError("event emitter capabilities do not have an HTTP route")


class CapabilityKeySelector(str, Enum):
    """Capability key selector mode."""

    PRIMARY = "primary"
    CONCRETE = "concrete"


@dataclass(frozen=True)
class PrincipalSelector:
    """Effective-principal selector for Aion control-plane requests.

    The selector is request metadata, not an authorization grant. Aion API
    routes validate that the authenticated caller may act as the selected
    principal.
    """

    kind: PrincipalSelectorKind
    value: str

    @classmethod
    def agent_environment(cls, agent_environment_id: str) -> Self:
        """Create a selector for an agent environment principal.

        Args:
            agent_environment_id: Agent environment identifier.

        Returns:
            A principal selector for the environment.
        """
        return cls(
            PrincipalSelectorKind.AGENT_ENVIRONMENT,
            _require_value("agent_environment_id", agent_environment_id),
        )

    @classmethod
    def agent_identity(cls, agent_identity_id: str) -> Self:
        """Create a selector for an agent identity principal.

        Args:
            agent_identity_id: Agent identity identifier.

        Returns:
            A principal selector for the identity.
        """
        return cls(
            PrincipalSelectorKind.AGENT_IDENTITY,
            _require_value("agent_identity_id", agent_identity_id),
        )

    @classmethod
    def agent_at_name(cls, agent_at_name: str) -> Self:
        """Create a selector for an agent principal addressed by ``@name``.

        Args:
            agent_at_name: Agent handle with or without the leading ``@``.

        Returns:
            A principal selector for the handle.
        """
        return cls(
            PrincipalSelectorKind.AGENT_AT_NAME,
            _normalize_at_name(agent_at_name),
        )

    @classmethod
    def from_header_value(cls, raw: str) -> Self:
        """Parse an ``Aion-Principal-Selector`` header value.

        Args:
            raw: Header value using an abstract Aion resource URI.

        Returns:
            The parsed principal selector.

        Raises:
            ValueError: If the header value is not valid.
        """
        return cls.from_resource_uri(raw.strip())

    @classmethod
    def from_resource_uri(cls, raw: str) -> Self:
        """Parse an abstract Aion principal resource URI.

        Args:
            raw: URI using an ``aion://agent/...`` principal resource shape.

        Returns:
            The parsed principal selector.

        Raises:
            ValueError: If the URI is not a valid principal selector.
        """
        kind, value = _parse_principal_selector_resource_uri(raw)
        if kind == PrincipalSelectorKind.AGENT_ENVIRONMENT.value:
            return cls.agent_environment(value)
        if kind == PrincipalSelectorKind.AGENT_IDENTITY.value:
            return cls.agent_identity(value)
        if kind == PrincipalSelectorKind.AGENT_AT_NAME.value:
            return cls.agent_at_name(value)
        raise ValueError(
            f"{AION_PRINCIPAL_SELECTOR_HEADER} cannot select {kind} resources"
        )

    def to_header_value(self) -> str:
        """Return the HTTP header value for this selector.

        Returns:
            A canonical abstract Aion resource URI.
        """
        return _aion_resource_uri(self.kind.value, self.value)

    def __str__(self) -> str:
        """Return the materialized selector resource URI.

        Returns:
            A canonical abstract Aion resource URI.
        """
        return self.to_header_value()

    def to_headers(self) -> dict[str, str]:
        """Return HTTP headers for this principal selector.

        Returns:
            A header mapping containing ``Aion-Principal-Selector``.
        """
        return {AION_PRINCIPAL_SELECTOR_HEADER: self.to_header_value()}

    def to_gql_value(self) -> str:
        """Return the GraphQL value for this selector.

        Returns:
            The canonical resource URI accepted by GraphQL principal
            arguments.
        """
        return self.to_header_value()


@dataclass(frozen=True)
class CapabilitySubject:
    """Capability-addressed control-plane subject.

    Capability subjects identify the resource or agent surface being addressed.
    They are intentionally separate from the effective principal selector.
    """

    kind: CapabilitySubjectKind
    value: str

    @classmethod
    def deployment(cls, deployment_id: str) -> Self:
        """Address the control surface of a deployment.

        Args:
            deployment_id: Identifier of the deployment to control.
        """
        return cls(CapabilitySubjectKind.DEPLOYMENT, _require_value("deployment_id", deployment_id))

    @classmethod
    def distribution(cls, distribution_id: str) -> Self:
        """Create a subject for a distribution.

        Args:
            distribution_id: Distribution identifier.

        Returns:
            A capability subject for the distribution.
        """
        return cls(
            CapabilitySubjectKind.DISTRIBUTION,
            _require_value("distribution_id", distribution_id),
        )

    @classmethod
    def environment(cls, agent_environment_id: str) -> Self:
        """Create a subject for an agent environment.

        Args:
            agent_environment_id: Agent environment identifier.

        Returns:
            A capability subject for the environment.
        """
        return cls(
            CapabilitySubjectKind.ENVIRONMENT,
            _require_value("agent_environment_id", agent_environment_id),
        )

    @classmethod
    def agent_environment(cls, agent_environment_id: str) -> Self:
        """Create a subject for an agent environment.

        Args:
            agent_environment_id: Agent environment identifier.

        Returns:
            A capability subject for the environment.
        """
        return cls.environment(agent_environment_id)

    @classmethod
    def agent_identity(cls, agent_identity_id: str) -> Self:
        """Create a subject for an agent identity.

        Args:
            agent_identity_id: Agent identity identifier.

        Returns:
            A capability subject for the identity.
        """
        return cls(
            CapabilitySubjectKind.AGENT_IDENTITY,
            _require_value("agent_identity_id", agent_identity_id),
        )

    @classmethod
    def agent_at_name(cls, agent_at_name: str) -> Self:
        """Create a subject for an agent addressed by ``@name``.

        Args:
            agent_at_name: Agent handle with or without the leading ``@``.

        Returns:
            A capability subject for the handle.
        """
        return cls(
            CapabilitySubjectKind.AGENT_AT_NAME,
            _normalize_at_name(agent_at_name),
        )

    @classmethod
    def from_runtime_context(
        cls,
        context: AionRuntimeContext | None,
        *,
        source: CapabilitySubjectSource = CapabilitySubjectSource.ACTIVE_ENVIRONMENT,
    ) -> Self | None:
        """Create a capability subject from a runtime context, if possible.

        Args:
            context: Current Aion runtime context.
            source: Runtime-context entity to address. The default is the
                active agent environment because that is the most common
                direct daemon target. Use ``INCOMING_DISTRIBUTION`` when an
                agent wants tools for the distribution that delivered the
                request.

        Returns:
            A capability subject derived from ``source``, or ``None`` when the
            requested runtime entity is unavailable.
        """
        if context is None:
            return None
        if source == CapabilitySubjectSource.ACTIVE_ENVIRONMENT:
            environment = context.get_environment()
            if environment is None:
                return None
            return cls.environment(environment.id)
        if source == CapabilitySubjectSource.INCOMING_DISTRIBUTION:
            distribution = context.get_distribution()
            if distribution is None:
                return None
            return cls.distribution(distribution.id)
        identity = context.get_principal_identity()
        if identity is None:
            return None
        return cls.agent_identity(identity.id)

    def to_gql_input(self) -> CapabilitySubjectGQLInput:
        """Return the generated GraphQL input for this subject.

        Returns:
            A ``CapabilitySubjectGQLInput`` selecting exactly one subject.
        """
        CapabilitySubjectGQLInput = _capability_subject_gql_input_type()
        if self.kind == CapabilitySubjectKind.DEPLOYMENT:
            return CapabilitySubjectGQLInput(deployment_id=self.value)
        if self.kind == CapabilitySubjectKind.DISTRIBUTION:
            return CapabilitySubjectGQLInput(distribution_id=self.value)
        if self.kind == CapabilitySubjectKind.ENVIRONMENT:
            return CapabilitySubjectGQLInput(agent_environment_id=self.value)
        if self.kind == CapabilitySubjectKind.AGENT_IDENTITY:
            return CapabilitySubjectGQLInput(agent_identity_id=self.value)
        return CapabilitySubjectGQLInput(agent_at_name=self.value)

    @property
    def server_name_fragment(self) -> str:
        """Return a stable name fragment for framework MCP clients.

        Returns:
            A lower-risk identifier fragment derived from the subject kind and
            value.
        """
        value = self.value.replace("-", "_").replace("@", "").replace(".", "_")
        return f"{self.kind.value.replace('-', '_')}_{value}"


@dataclass(frozen=True)
class CapabilityKey:
    """Selector for a capability key.

    A primary selector is intentionally not encoded as the literal string
    ``"primary"``. It means "resolve the primary enabled capability of this
    kind for the addressed subject." Concrete keys identify one exact
    behavior-declared capability such as ``mcp.twitter.distribution``.
    """

    selector: CapabilityKeySelector
    value: str | None = None

    @classmethod
    def primary(cls) -> Self:
        """Create a primary capability-key selector.

        Returns:
            A selector that asks the control plane to resolve the primary
            capability for a kind and subject.
        """
        return cls(CapabilityKeySelector.PRIMARY)

    @classmethod
    def concrete(cls, value: str) -> Self:
        """Create a selector for one concrete capability key.

        Args:
            value: Behavior-declared capability key.

        Returns:
            A concrete capability-key selector.
        """
        return cls(
            CapabilityKeySelector.CONCRETE,
            _require_value("capability_key", value),
        )

    @property
    def is_primary(self) -> bool:
        """Return whether this selector addresses the primary capability."""
        return self.selector == CapabilityKeySelector.PRIMARY

    @property
    def is_concrete(self) -> bool:
        """Return whether this selector addresses a concrete capability key."""
        return self.selector == CapabilityKeySelector.CONCRETE

    def require_concrete(self) -> str:
        """Return the concrete key or raise if this is a primary selector.

        Returns:
            The concrete capability key.

        Raises:
            ValueError: If this selector is primary.
        """
        if self.value is None:
            raise ValueError("primary capability selector has no concrete key")
        return self.value

    @property
    def server_name_fragment(self) -> str:
        """Return a stable name fragment for framework MCP clients."""
        if self.is_primary:
            return "primary"
        return _name_fragment(self.require_concrete())


@dataclass(frozen=True)
class CapabilityReference:
    """SDK-level reference to a control-plane capability surface.

    A reference combines the optional addressed subject, capability kind, and
    key selector. This is an SDK addressing model, not proof that a concrete
    route or capability exists on the current server. Subjectless keyed MCP
    references address system-owned capabilities, such as
    ``/mcp/capabilities/mcp.aion.metatools``. Subjectless primary references
    can be represented for low-level route-shape tests, but current system
    endpoints are expected to be keyed. Subject-qualified references address
    runtime capabilities exposed by distributions, environments, or agent
    identities.
    """

    kind: CapabilityKind
    subject: CapabilitySubject | None = None
    key: CapabilityKey = CapabilityKey.primary()
    nearest: bool = False

    def __post_init__(self):
        if self.nearest and (self.subject is not None or self.kind != CapabilityKind.MCP_SERVER
                             or not self.key.is_concrete or not isinstance(self.key.value, str)
                             or not self.key.value.strip()):
            raise ValueError("Nearest MCP references require a concrete key and no subject.")

    @classmethod
    def nearest_mcp(cls, *, key: CapabilityKey | str) -> Self:
        """Request the closest authorized MCP binding for the current execution.

        Args:
            key: Concrete, case-sensitive capability key. Primary selection requires an exact address.

        Returns:
            A lookup reference for authenticated loaders or resolution.
        """
        if isinstance(key, CapabilityKey):
            key = key.require_concrete()
        if not isinstance(key, str):
            raise ValueError("A concrete capability key is required.")
        return cls(CapabilityKind.MCP_SERVER, key=CapabilityKey.concrete(key), nearest=True)

    @classmethod
    def mcp(
        cls,
        subject: CapabilitySubject | None = None,
        *,
        key: CapabilityKey | str | None = None,
    ) -> Self:
        """Create an MCP server capability reference.

        Args:
            subject: Optional subject exposing the MCP capability. ``None``
                addresses an application-owned MCP capability.
            key: Concrete capability key or ``CapabilityKey.primary()``. When
                omitted, the reference selects the primary MCP capability.

        Returns:
            An MCP capability reference.
        """
        return cls(
            kind=CapabilityKind.MCP_SERVER,
            subject=subject,
            key=_capability_key(key),
        )

    @classmethod
    def primary_mcp(cls, subject: CapabilitySubject) -> Self:
        """Create a subject-qualified primary MCP capability reference.

        Args:
            subject: Subject whose primary MCP capability should be resolved.

        Returns:
            A primary MCP capability reference for ``subject``.
        """
        return cls.mcp(subject, key=CapabilityKey.primary())

    @classmethod
    def global_mcp(
        cls,
        *,
        key: CapabilityKey | str | None = None,
    ) -> Self:
        """Create a reference to the application metatools MCP server.

        Args:
            key: Optional concrete system MCP key. Omitted values select the
                built-in metatools MCP key. Use ``CapabilityReference.mcp`` with
                ``CapabilityKey.primary()`` only when intentionally addressing
                the low-level unkeyed route shape.

        Returns:
            The subjectless MCP capability reference.
        """
        selected_key = AION_METATOOLS_MCP_CAPABILITY_KEY if key is None else key
        return cls.mcp(None, key=selected_key)

    @classmethod
    def a2a(
        cls,
        subject: CapabilitySubject | None = None,
        *,
        key: CapabilityKey | str | None = None,
    ) -> Self:
        """Create an A2A endpoint capability reference.

        Args:
            subject: Optional subject exposing the A2A endpoint. ``None``
                addresses a subjectless system route shape.
            key: Concrete endpoint key or ``CapabilityKey.primary()``. Concrete
                keys are routed under ``/a2a/capabilities/{key}``.

        Returns:
            An A2A endpoint capability reference.
        """
        return cls(
            kind=CapabilityKind.A2A_ENDPOINT,
            subject=subject,
            key=_capability_key(key),
        )

    @classmethod
    def primary_a2a(cls, subject: CapabilitySubject) -> Self:
        """Create a subject-qualified primary A2A endpoint reference.

        Args:
            subject: Subject whose primary A2A endpoint should be resolved.

        Returns:
            A primary A2A endpoint reference for ``subject``.
        """
        return cls.a2a(subject, key=CapabilityKey.primary())

    @classmethod
    def from_runtime_context(
        cls,
        context: AionRuntimeContext | None,
        *,
        kind: CapabilityKind = CapabilityKind.MCP_SERVER,
        source: CapabilitySubjectSource = CapabilitySubjectSource.ACTIVE_ENVIRONMENT,
        key: CapabilityKey | str | None = None,
    ) -> Self | None:
        """Create a capability reference from a runtime context.

        Args:
            context: Current Aion runtime context.
            kind: Capability kind to address.
            source: Runtime-context entity to address as the subject.
            key: Capability key selector. Omitted values select primary.

        Returns:
            A capability reference, or ``None`` when the selected subject is not
            present in the runtime context.
        """
        subject = CapabilitySubject.from_runtime_context(context, source=source)
        if subject is None:
            return None
        return cls(kind=kind, subject=subject, key=_capability_key(key))

    @property
    def server_name_fragment(self) -> str:
        """Return a stable framework-client server-name fragment."""
        subject = (
            "global"
            if self.subject is None
            else self.subject.server_name_fragment
        )
        return (
            f"{subject}_{self.kind.route_segment}_"
            f"{self.key.server_name_fragment}"
        )


@dataclass(frozen=True)
class RuntimeCapabilityReference:
    """Template for resolving a capability reference from runtime context.

    Framework integrations use this type when the desired subject is not known
    until an Aion request arrives. For example, an agent can ask for the
    primary MCP server attached to the incoming distribution without knowing
    the distribution id at graph or ADK agent construction time.
    """

    kind: CapabilityKind = CapabilityKind.MCP_SERVER
    source: CapabilitySubjectSource = CapabilitySubjectSource.ACTIVE_ENVIRONMENT
    key: CapabilityKey = CapabilityKey.primary()

    @classmethod
    def mcp(
        cls,
        *,
        source: CapabilitySubjectSource = CapabilitySubjectSource.ACTIVE_ENVIRONMENT,
        key: CapabilityKey | str | None = None,
    ) -> Self:
        """Create a runtime-resolved MCP capability reference template.

        Args:
            source: Runtime-context entity that supplies the capability
                subject.
            key: Concrete capability key or ``CapabilityKey.primary()``. When
                omitted, the reference selects the primary MCP capability.

        Returns:
            A runtime-resolved MCP reference template.
        """
        return cls(
            kind=CapabilityKind.MCP_SERVER,
            source=source,
            key=_capability_key(key),
        )

    @classmethod
    def primary_mcp(
        cls,
        source: CapabilitySubjectSource = CapabilitySubjectSource.ACTIVE_ENVIRONMENT,
    ) -> Self:
        """Create a runtime-resolved primary MCP reference template.

        Args:
            source: Runtime-context entity that supplies the capability
                subject.

        Returns:
            A template for resolving that subject's primary MCP server.
        """
        return cls.mcp(source=source, key=CapabilityKey.primary())

    def resolve(
        self,
        context: AionRuntimeContext | None,
    ) -> CapabilityReference | None:
        """Resolve this template against a runtime context.

        Args:
            context: Current Aion runtime context.

        Returns:
            A concrete SDK capability reference, or ``None`` when the selected
            runtime subject is unavailable.
        """
        return CapabilityReference.from_runtime_context(
            context,
            kind=self.kind,
            source=self.source,
            key=self.key,
        )


def _capability_key(key: CapabilityKey | str | None) -> CapabilityKey:
    if key is None:
        return CapabilityKey.primary()
    if isinstance(key, CapabilityKey):
        return key
    return CapabilityKey.concrete(key)


def _capability_subject_gql_input_type() -> type[CapabilitySubjectGQLInput]:
    from aion.api.gql.generated.graphql_client.input_types import (
        CapabilitySubjectGQLInput,
    )

    return CapabilitySubjectGQLInput


def _require_value(field_name: str, value: Any) -> str:
    normalized = str(value).strip()
    if not normalized:
        raise ValueError(f"{field_name} must not be empty")
    return normalized


def _aion_resource_uri(kind: str, value: str) -> str:
    return f"{AION_RESOURCE_URI_SCHEME}://{kind}/{quote(value, safe='')}"


def _parse_principal_selector_resource_uri(raw: str) -> tuple[str, str]:
    parsed = urlsplit(raw.strip())
    if (
        parsed.scheme != AION_RESOURCE_URI_SCHEME
        or not parsed.netloc
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            f"{AION_PRINCIPAL_SELECTOR_HEADER} must use "
            "an abstract Aion resource URI"
        )

    segments = [segment for segment in parsed.path.split("/") if segment]
    if parsed.netloc != "agent":
        raise ValueError(
            f"{AION_PRINCIPAL_SELECTOR_HEADER} cannot select "
            f"{parsed.netloc} resources"
        )
    if len(segments) == 2 and segments[0] == "environment":
        return (
            PrincipalSelectorKind.AGENT_ENVIRONMENT.value,
            _require_value("resource_uri", unquote(segments[1])),
        )
    if len(segments) == 2 and segments[0] == "identity":
        if segments[1] == "name":
            raise ValueError(
                f"{AION_PRINCIPAL_SELECTOR_HEADER} resource URI must include "
                "an agent identity name"
            )
        return (
            PrincipalSelectorKind.AGENT_IDENTITY.value,
            _require_value("resource_uri", unquote(segments[1])),
        )
    if (
        len(segments) == 3
        and segments[0] == "identity"
        and segments[1] == "name"
    ):
        return (
            PrincipalSelectorKind.AGENT_AT_NAME.value,
            _require_value("resource_uri", unquote(segments[2])),
        )

    raise ValueError(
        f"{AION_PRINCIPAL_SELECTOR_HEADER} must use a supported "
        "agent principal resource URI"
    )


def _normalize_at_name(value: str) -> str:
    normalized = _require_value("agent_at_name", value)
    if normalized.startswith("@"):
        normalized = normalized[1:]
    if not normalized:
        raise ValueError("agent_at_name must not be empty")
    return normalized


def _name_fragment(value: str) -> str:
    return (
        value.replace("-", "_")
        .replace("@", "")
        .replace(".", "_")
        .replace("/", "_")
    )


__all__ = [
    "AION_METATOOLS_MCP_CAPABILITY_KEY",
    "AION_PRINCIPAL_SELECTOR_HEADER",
    "AION_RESOURCE_URI_SCHEME",
    "CapabilityKey",
    "CapabilityKeySelector",
    "CapabilityKind",
    "CapabilityReference",
    "CapabilitySubject",
    "CapabilitySubjectKind",
    "CapabilitySubjectSource",
    "PrincipalSelector",
    "PrincipalSelectorKind",
    "RuntimeCapabilityReference",
]
