"""``aion validate``: what it checks, what it sends to the platform, and how it exits."""

from __future__ import annotations

import importlib
import json
from contextlib import asynccontextmanager
from textwrap import dedent

import httpx
import pytest
from asyncclick.testing import CliRunner

from aion.core.config.reader import sdk_version
from aion.api.gql.generated.graphql_client import ValidateAgentRegistration
from aion.api.gql.generated.graphql_client.exceptions import GraphQLClientGraphQLMultiError
from aion.cli.cli import cli

service = importlib.import_module("aion.cli.services.validate")

SEO_AGENT = """
aion:
  agents:
    seo-opportunity-agent:
      path: agent.py
      name: SEO opportunities
      configuration:
        page_scopes:
          type: array
          items:
            type: string
          required: true
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A project directory the command runs in; write its aion.yaml with the returned function."""
    monkeypatch.chdir(tmp_path)

    def write(text: str) -> None:
        (tmp_path / "aion.yaml").write_text(dedent(text), encoding="utf-8")

    return write


@pytest.fixture
def credentials(monkeypatch):
    from aion.core.settings import api_settings

    monkeypatch.setattr(api_settings, "client_id", "test-client", raising=False)
    monkeypatch.setattr(api_settings, "client_secret", "test-secret", raising=False)


@pytest.fixture
def platform(monkeypatch):
    """The control plane's answer to validateAgentRegistration, and the calls it received."""
    calls: list[dict] = []
    state = {"answer": {"valid": True, "issues": []}, "error": None}

    class Client:
        async def validate_agent_registration(self, **kwargs):
            calls.append(kwargs)
            if state["error"] is not None:
                raise state["error"]
            return ValidateAgentRegistration.model_validate({"validateAgentRegistration": state["answer"]})

    @asynccontextmanager
    async def context_client():
        yield Client()

    import aion.api.gql as gql

    monkeypatch.setattr(gql, "AionGqlContextClient", context_client)
    state["calls"] = calls
    return state


async def test_sends_the_documents_a_deployment_publishes(project, credentials, platform) -> None:
    project(SEO_AGENT)

    result = await CliRunner().invoke(cli, ["validate"])

    assert result.exit_code == 0, result.output
    assert "the platform accepts every agent" in result.output
    (call,) = platform["calls"]
    assert call["version_id"] is None
    assert call["manifest"] == {
        "apiVersion": "aion.manifest/v1",
        "name": "aion-agent-server",
        "endpoints": {"seo-opportunity-agent": "/agents/seo-opportunity-agent"},
    }
    behavior = call["behaviors"]["seo-opportunity-agent"]
    assert behavior["agentCard"]["name"] == "SEO opportunities"
    assert behavior["agentCard"]["supportedInterfaces"][0]["url"] == "http://localhost/agents/seo-opportunity-agent"
    assert behavior["configuration"]["protocolVersion"] == "aion.agent.configuration/v1"
    page_scopes = behavior["configuration"]["configuration"]["page_scopes"]
    assert page_scopes["type"] == "array" and page_scopes["required"] is True
    assert "default" not in page_scopes


async def test_reports_the_platforms_issues_and_exits_with_1(project, credentials, platform) -> None:
    project(SEO_AGENT)
    platform["answer"] = {
        "valid": False,
        "issues": [{
            "field": "configurationSchema.page_scopes",
            "message": "is required but has no default",
            "behaviorKey": "seo-opportunity-agent",
        }],
    }

    result = await CliRunner().invoke(cli, ["validate"])

    assert result.exit_code == 1
    assert result.output == (
        "Found 1 issue:\n"
        "  seo-opportunity-agent: configurationSchema.page_scopes: is required but has no default\n"
    )


async def test_json_prints_the_platforms_shape(project, credentials, platform) -> None:
    project(SEO_AGENT)
    issue = {
        "field": "configurationSchema.page_scopes",
        "message": "is required but has no default",
        "behaviorKey": "seo-opportunity-agent",
    }
    platform["answer"] = {"valid": False, "issues": [issue]}

    result = await CliRunner().invoke(cli, ["validate", "--json"])

    assert result.exit_code == 1
    assert json.loads(result.output) == {"valid": False, "issues": [issue], "warnings": []}


async def test_version_id_is_passed_to_the_platform(project, credentials, platform) -> None:
    project(SEO_AGENT)

    result = await CliRunner().invoke(cli, ["validate", "--version-id", "version-1"])

    assert result.exit_code == 0, result.output
    assert platform["calls"][0]["version_id"] == "version-1"


async def test_refuses_without_credentials_unless_local(project, platform, monkeypatch) -> None:
    from aion.core.settings import api_settings

    monkeypatch.setattr(api_settings, "client_id", None, raising=False)
    monkeypatch.setattr(api_settings, "client_secret", None, raising=False)
    project(SEO_AGENT)

    refused = await CliRunner().invoke(cli, ["validate"])
    local = await CliRunner().invoke(cli, ["validate", "--local"])

    assert refused.exit_code == 1
    assert "AION_CLIENT_ID and AION_CLIENT_SECRET" in refused.output
    assert "check aion.yaml only with:\n\n  aion validate --local" in refused.output
    assert local.exit_code == 0, local.output
    assert local.output == "aion.yaml is valid; the platform was not asked (--local)\n"
    assert platform["calls"] == []


async def test_reports_what_aion_serve_would_refuse_without_asking_the_platform(
        project, credentials, platform,
) -> None:
    project("""
    aion:
      agents:
        seo:
          path: agent.py
          version: one
    """)

    result = await CliRunner().invoke(cli, ["validate", "--json"])

    assert result.exit_code == 1
    report = json.loads(result.output)
    assert report["valid"] is False
    (issue,) = report["issues"]
    assert issue["field"] == "aion.yaml"
    assert issue["message"] == "Invalid key 'aion.agents.seo.version': Version must be in format X.Y.Z"
    assert platform["calls"] == []


async def test_an_unsupported_key_is_a_warning_and_the_file_stays_valid(project, credentials, platform) -> None:
    project("""
    aion:
      agents:
        seo:
          path: agent.py
          nmae: SEO
      mcp:
        port: 9000
    """)

    result = await CliRunner().invoke(cli, ["validate", "--local"])

    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        f"Unsupported keys in aion.yaml (ignored by aionto-sdk {sdk_version()}):",
        "  - aion.agents.seo.nmae",
        "  - aion.mcp",
        "aion.yaml is valid; the platform was not asked (--local)",
    ]


async def test_unsupported_keys_are_warnings_beside_the_issues(project, credentials, platform) -> None:
    project("""
    aion:
      agents:
        seo:
          path: agent.py
          version: one
      mcp:
        port: 9000
    """)

    result = await CliRunner().invoke(cli, ["validate", "--json"])

    assert result.exit_code == 1
    report = json.loads(result.output)
    assert [issue["message"] for issue in report["issues"]] == [
        "Invalid key 'aion.agents.seo.version': Version must be in format X.Y.Z"
    ]
    assert report["warnings"] == [{
        "field": "aion.yaml",
        "message": f"Unsupported key 'aion.mcp' is ignored by aionto-sdk {sdk_version()}",
        "behaviorKey": None,
    }]
    assert platform["calls"] == []

    text = await CliRunner().invoke(cli, ["validate", "--local"])

    assert text.output.splitlines() == [
        f"Unsupported keys in aion.yaml (ignored by aionto-sdk {sdk_version()}):",
        "  - aion.mcp",
        "Invalid keys in aion.yaml:",
        "  - aion.agents.seo.version: Version must be in format X.Y.Z",
    ]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (None, "Configuration file not found"),
        ("aion: [", "Invalid YAML syntax in configuration file"),
        ("aion:\n  agents: {}\n", "No agents configured, please add agents to aion.yaml"),
    ],
)
async def test_reports_a_file_aion_serve_cannot_read(project, credentials, platform, text, message) -> None:
    if text is not None:
        project(text)

    result = await CliRunner().invoke(cli, ["validate", "--json"])

    assert result.exit_code == 1
    (issue,) = json.loads(result.output)["issues"]
    assert issue["message"].startswith(message)
    assert platform["calls"] == []


async def test_reports_options_given_to_an_extension_that_takes_none(project, credentials, platform) -> None:
    project("""
    aion:
      agents:
        seo:
          path: agent.py
          enabled_extensions:
            - https://docs.aion.to/a2a/extensions/aion/cron/1.0.0:
                every: 5m
    """)

    result = await CliRunner().invoke(cli, ["validate", "--json"])

    assert result.exit_code == 1
    (issue,) = json.loads(result.output)["issues"]
    assert issue["behaviorKey"] == "seo"
    assert "takes none" in issue["message"]
    assert platform["calls"] == []


async def test_a_platform_failure_ends_the_command_with_its_reason(project, credentials, platform) -> None:
    project(SEO_AGENT)
    platform["error"] = GraphQLClientGraphQLMultiError.from_errors_dicts([{"message": "Not authorized"}])

    result = await CliRunner().invoke(cli, ["validate"])

    assert result.exit_code == 1
    assert "The platform could not check the agents: Not authorized" in result.output


async def test_the_gql_client_omits_an_absent_version_id() -> None:
    """The query is sent without versionId, so the platform checks a first deployment."""
    from aion.api.gql.client import AionGqlClient
    from aion.api.gql.generated.graphql_client.client import GqlClient

    bodies: list[dict] = []

    def respond(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {"validateAgentRegistration": {"valid": True, "issues": []}}})

    client = AionGqlClient()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client.client = GqlClient(url="https://control-plane.test/graphql", http_client=http)
        client._is_initialized = True
        await client.validate_agent_registration(manifest={"m": 1}, behaviors={"b": 2})
        await client.validate_agent_registration(manifest={"m": 1}, behaviors={"b": 2}, version_id="v1")

    assert bodies[0]["variables"] == {"manifest": {"m": 1}, "behaviors": {"b": 2}}
    assert bodies[1]["variables"] == {"manifest": {"m": 1}, "behaviors": {"b": 2}, "versionId": "v1"}
