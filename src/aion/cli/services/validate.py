"""Checking a project's agent declarations before it is deployed.

``aion validate`` answers the question a deployment answers too late: will the
platform accept these agents? It checks in two steps.

1. Locally: ``aion.yaml`` is read by the reader ``aion serve`` uses, so a file
   ``aion serve`` would refuse - bad YAML, an unknown key, a value of the wrong
   type, no agents, options given to an extension that takes none - is
   reported here with the same message.
2. On the platform: the documents a deployment publishes for registration
   are built from the configuration as the server builds them - the manifest
   at ``/.well-known/manifest.json``, and for each agent its Agent Card and
   its ``/.well-known/configuration.json`` - and sent to the control plane's
   ``validateAgentRegistration`` query, which applies the checks
   ``registerVersion`` applies to a deployment.

The second step needs the deployment credentials ``AION_CLIENT_ID`` and
``AION_CLIENT_SECRET``. Agent code is not imported: the documents come from
``aion.yaml`` alone, as they do on a running server.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from aion.core.config.exceptions import ConfigurationError
from aion.core.exceptions import AionError

__all__ = [
    "CARD_BASE_URL",
    "PlatformCheckError",
    "ValidationIssue",
    "ValidationReport",
    "build_registration_documents",
    "check_configuration",
    "check_on_platform",
    "format_report",
]

CARD_BASE_URL = "http://localhost"
"""The host the Agent Cards are built for: a card names its agent's URL, and
the platform checks that the card has one, not where it points."""

CONFIGURATION_FIELD = "aion.yaml"
"""The ``field`` of an issue found in ``aion.yaml`` itself."""

SCHEMA_REFUSAL = "Configuration validation failed"
"""The reader's message for a file it parsed and whose keys or values it refused."""


class PlatformCheckError(AionError):
    """The platform could not be asked whether it accepts the agents, or did not answer."""


@dataclass(frozen=True)
class ValidationIssue:
    """One reason the declarations would not be accepted.

    Attributes:
        field: Where the problem is: ``aion.yaml`` for the file itself, or the
            platform's path to the field it refused, such as
            ``configurationSchema.page_scopes``.
        message: What is wrong with it.
        behavior_key: The agent's id in ``aion.yaml``, when the issue is
            about one agent.
    """

    field: str
    message: str
    behavior_key: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        """The issue in the platform's shape: ``field``, ``message``, ``behaviorKey``."""
        return {"field": self.field, "message": self.message, "behaviorKey": self.behavior_key}


@dataclass
class ValidationReport:
    """What the check found.

    Attributes:
        issues: Every issue, the local ones first.
        platform_checked: Whether the platform checked the documents; false
            with ``--local`` and when the local check already failed.
    """

    issues: list[ValidationIssue] = field(default_factory=list)
    platform_checked: bool = False

    @property
    def valid(self) -> bool:
        """True when nothing was found."""
        return not self.issues

    def to_dict(self) -> dict[str, Any]:
        """The report in the platform's shape, as ``--json`` prints it."""
        return {"valid": self.valid, "issues": [issue.to_dict() for issue in self.issues]}


def check_configuration(config_path: Optional[Path] = None) -> tuple[Any, list[ValidationIssue]]:
    """Read ``aion.yaml`` as ``aion serve`` reads it.

    Args:
        config_path: The file to read; ``aion.yaml`` of the project by default.

    Returns:
        The parsed ``AionConfig``, or ``None`` when the file is refused, and
        the issues found. Each line of a refusal is an issue of its own.
    """
    from aion.core.config.reader import AionConfigReader

    try:
        config = AionConfigReader(config_path=config_path).load_and_validate_config()
    except ConfigurationError as error:
        return None, _configuration_issues(error)

    if not config.agents:
        return None, [ValidationIssue(CONFIGURATION_FIELD, "No agents configured, please add agents to aion.yaml")]

    issues: list[ValidationIssue] = []
    for agent_id, agent_config in config.agents.items():
        try:
            _register_agent_extensions(agent_config)
        except ConfigurationError as error:
            issues.append(ValidationIssue(CONFIGURATION_FIELD, error.message, agent_id))
    return (None if issues else config), issues


def _configuration_issues(error: ConfigurationError) -> list[ValidationIssue]:
    """The issues one refusal of the reader stands for.

    A refused schema lists one problem per line of its details, and each is an
    issue of its own; any other refusal, such as a YAML syntax error, is one
    issue with its details on the same line.
    """
    lines = [line.strip() for line in (error.details or "").splitlines() if line.strip()]
    if error.message == SCHEMA_REFUSAL and lines:
        return [ValidationIssue(CONFIGURATION_FIELD, line) for line in lines]
    if not lines:
        return [ValidationIssue(CONFIGURATION_FIELD, error.message)]
    return [ValidationIssue(CONFIGURATION_FIELD, f"{error.message}: {' '.join(lines)}")]


def _register_agent_extensions(agent_config: Any) -> None:
    """Register the extensions an agent enables, as its server does before it builds the card.

    The card lists the extensions the registry advertises, so the registry has
    to hold this agent's ones when its card is built. Options given to a URI
    that takes none are refused here as they are on the server.

    Raises:
        ConfigurationError: ``enabled_extensions`` gives options to a URI
            that takes none.
    """
    from aion.server.agent.execution.extensions import register_extensions

    register_extensions(agent_config)


def build_registration_documents(config: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """The documents a deployment of ``config`` publishes for its registration.

    Args:
        config: The project's ``AionConfig``.

    Returns:
        The manifest, and for each agent id its ``agentCard`` and its
        ``configuration`` document, as JSON values.
    """
    from a2a.server.request_handlers.response_helpers import agent_card_to_dict

    from aion.core.config import AgentConfigurationCollector
    from aion.proxy.constants import AGENT_PROXY_PREFIX
    from aion.server.agent.card import AionAgentCard
    from aion.server.types import ConfigurationFileResponse
    from aion.server.utils.deployment import generate_a2a_manifest, get_protocol_version

    # a2a-sdk warns about a card without skills each time it serializes one; the
    # command reports what the platform accepts, so its output is the report alone.
    logging.getLogger("a2a").addHandler(logging.NullHandler())

    manifest = generate_a2a_manifest(list(config.agents), endpoint_template=AGENT_PROXY_PREFIX)
    behaviors: dict[str, Any] = {}
    for agent_id, agent_config in config.agents.items():
        _register_agent_extensions(agent_config)
        card = AionAgentCard.from_config(
            config=agent_config,
            base_url=CARD_BASE_URL + AGENT_PROXY_PREFIX.format(agent_id=agent_id),
        )
        configuration = ConfigurationFileResponse(
            protocolVersion=get_protocol_version(),
            configuration=AgentConfigurationCollector(agent_config.configuration).collect(),
        )
        behaviors[agent_id] = {
            "agentCard": agent_card_to_dict(card),
            "configuration": configuration.model_dump(mode="json", exclude_none=True),
        }
    return manifest.model_dump(mode="json", by_alias=True, exclude_none=True), behaviors


async def check_on_platform(
        manifest: dict[str, Any],
        behaviors: dict[str, Any],
        *,
        version_id: Optional[str] = None,
) -> list[ValidationIssue]:
    """Ask the control plane whether it would register these documents.

    Args:
        manifest: The deployment's manifest.
        behaviors: Each agent's ``agentCard`` and ``configuration`` document.
        version_id: A deployment version whose registered agents the
            documents are compared with; without it they are checked as a
            first deployment.

    Returns:
        The issues the platform found; empty when it accepts them.

    Raises:
        PlatformCheckError: The platform could not be asked, or did not
            answer: authentication, authorization and service failures.
    """
    import httpx

    from aion.api.gql import AionGqlContextClient
    from aion.api.gql.generated.graphql_client.exceptions import GraphQLClientError

    try:
        async with AionGqlContextClient() as client:
            result = await client.validate_agent_registration(
                manifest=manifest, behaviors=behaviors, version_id=version_id,
            )
    except (AionError, GraphQLClientError, httpx.HTTPError) as error:
        raise PlatformCheckError(f"The platform could not check the agents: {error}") from error
    validation = result.validate_agent_registration
    if validation is None:
        raise PlatformCheckError("The platform could not check the agents: it returned no result")
    return [
        ValidationIssue(issue.field, issue.message, issue.behavior_key)
        for issue in validation.issues
    ]


def format_report(report: ValidationReport, *, as_json: bool = False) -> str:
    """Render the report for the terminal, or as JSON.

    Args:
        report: What the check found.
        as_json: Print ``{"valid": ..., "issues": [...]}`` instead of lines.
    """
    if as_json:
        return json.dumps(report.to_dict(), indent=2)
    if report.valid:
        if report.platform_checked:
            return "aion.yaml is valid: the platform accepts every agent"
        return "aion.yaml is valid; the platform was not asked (--local)"
    lines = [f"Found {len(report.issues)} issue{'s' if len(report.issues) != 1 else ''}:"]
    for issue in report.issues:
        agent = f"{issue.behavior_key}: " if issue.behavior_key else ""
        lines.append(f"  {agent}{issue.field}: {issue.message}")
    return "\n".join(lines)
