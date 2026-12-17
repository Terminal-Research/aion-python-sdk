"""Registration retry policy and operator messages during startup."""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID

import pytest

pytest.importorskip("httpx")

import httpx

import aion.cli.services.aion.deployment_register_version as register_version
from aion.api.http.jwt_manager import AionAuthState
from aion.api.gql.generated.graphql_client import (
    GraphQLClientGraphQLError,
    GraphQLClientGraphQLMultiError,
    GraphQLClientHttpError,
)


@pytest.fixture(autouse=True)
def instant_retries(monkeypatch):
    """Collapse the backoff so the tests exercise the policy, not the clock."""
    monkeypatch.setattr(register_version, "REGISTRATION_BASE_DELAY_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def unlatched_auth(monkeypatch):
    """Start each test with credentials that have not been rejected.

    ``aion_jwt_manager`` is a process-wide singleton, so a latch set by one test
    would silently disable retrying in every test that followed.
    """
    monkeypatch.setattr(
        register_version.aion_jwt_manager, "_auth_state", AionAuthState())


def install_failing_client(monkeypatch, exception, succeed_after=None):
    """Point the service at a client that raises, and count the attempts.

    Retrying is unbounded, so ``succeed_after`` is what ends the loop: every test
    states its own exit rather than borrowing one from a production limit. That is
    how the previous version of this file hung - it counted on the attempt budget
    to stop, and the day the budget went away it looped until it exhausted memory.
    """
    calls = {"count": 0}

    class FakeClient:
        async def register_version(self, version_id):
            calls["count"] += 1
            if succeed_after is not None and calls["count"] >= succeed_after:
                return None
            raise exception

    class FakeContextClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return FakeClient()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(
        register_version, "AionGqlContextClient", FakeContextClient)
    return calls


def http_error(status_code: int) -> GraphQLClientHttpError:
    """Build the transport-level error the client raises for a bare HTTP status."""
    return GraphQLClientHttpError(
        status_code=status_code, response=httpx.Response(status_code=status_code))


def graphql_errors(*codes: str) -> GraphQLClientGraphQLMultiError:
    """Build a GraphQL response carrying one error per code."""
    return GraphQLClientGraphQLMultiError(
        [GraphQLClientGraphQLError(message=code, extensions={"code": code})
         for code in codes],
        None)


def uncoded_graphql_error() -> GraphQLClientGraphQLMultiError:
    """Build a GraphQL error that carries no extensions at all."""
    return GraphQLClientGraphQLMultiError(
        [GraphQLClientGraphQLError(message="version already registered")], None)


@pytest.mark.parametrize(
    "error, retried",
    [
        # The case the retry was written for: a connect timeout shorter than the
        # outage it hit.
        (httpx.ConnectTimeout(""), True),
        # The platform could not answer, as against would not.
        (http_error(500), True),
        (http_error(400), False),
        # Registration is the platform reading back the endpoint we serve, so it
        # fails until the tunnel or ingress in front of us starts routing.
        (graphql_errors("SERVICE_UNAVAILABLE"), True),
        # An unlabelled failure is a refusal by default: guessing that it is
        # temporary is how a permanent one turns into silence.
        (uncoded_graphql_error(), False),
        # Every error transient, not any one - the other half rejects us again no
        # matter how long we wait for this half to clear.
        (graphql_errors("SERVICE_UNAVAILABLE", "BAD_USER_INPUT"), False),
    ],
)
async def test_which_failures_are_worth_retrying(monkeypatch, error, retried):
    """Waiting must be reserved for failures that waiting can fix."""
    calls = install_failing_client(monkeypatch, error, succeed_after=3)

    assert await register_version.AionDeploymentRegisterVersionService().execute([]) \
        is retried
    assert calls["count"] == (3 if retried else 1)


async def test_rejected_credentials_are_not_retried(monkeypatch):
    """A latched 401 means no amount of waiting will produce a token.

    Retrying is unbounded, so getting this wrong is no longer a wasted minute - it
    is a loop asking the platform forever with credentials it has already refused.
    """
    # The latch lives on the throwaway state installed by ``unlatched_auth``,
    # so tripping it here cannot leak into the next test.
    register_version.aion_jwt_manager._auth_state.mark_failed()
    calls = install_failing_client(monkeypatch, httpx.ConnectTimeout(""))

    assert not await register_version.AionDeploymentRegisterVersionService().execute([])
    assert calls["count"] == 1


def pending_health() -> GraphQLClientGraphQLMultiError:
    """The platform has received registration and is checking runtime health."""
    return GraphQLClientGraphQLMultiError(
        [GraphQLClientGraphQLError(
            message="Registration awaits runtime health confirmation.",
            extensions={"code": "SERVICE_UNAVAILABLE"})],
        None)


async def test_health_confirmation_on_fourth_attempt(monkeypatch, caplog):
    """Several normal startup deferrals should produce no warning."""
    caplog.set_level(logging.DEBUG)
    install_failing_client(monkeypatch, pending_health(), succeed_after=4)

    assert await register_version.AionDeploymentRegisterVersionService().execute([])

    assert [record.levelno for record in caplog.records] == [
        logging.INFO, logging.DEBUG, logging.DEBUG, logging.INFO]
    assert caplog.messages[0] == (
        "Waiting for runtime health confirmation. Registration will retry automatically.")
    assert caplog.messages[-1] == "Version registration completed successfully on attempt 4."


async def test_unrelated_outage_is_visible_immediately(monkeypatch, caplog):
    """The same GraphQL code also covers failures unrelated to health checks."""
    caplog.set_level(logging.DEBUG)
    install_failing_client(
        monkeypatch, graphql_errors("SERVICE_UNAVAILABLE"), succeed_after=4)

    assert await register_version.AionDeploymentRegisterVersionService().execute([])

    assert caplog.records[0].levelno == logging.WARNING
    assert "SERVICE_UNAVAILABLE" in caplog.messages[0]
    assert "locally" not in caplog.text


async def test_slow_registration_warns_once_during_backoff(monkeypatch, caplog):
    """A minute can elapse while the SDK sleeps between registration attempts."""
    caplog.set_level(logging.WARNING, logger=register_version.__name__)
    install_failing_client(monkeypatch, pending_health(), succeed_after=5)
    loop = asyncio.get_running_loop()
    call_later = loop.call_later

    def advance_to_warning(delay, callback, *args):
        assert delay == 60
        return call_later(0, callback, *args)

    monkeypatch.setattr(loop, "call_later", advance_to_warning)
    assert await register_version.AionDeploymentRegisterVersionService().execute([])

    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.WARNING
    assert "60 seconds" in caplog.messages[0]


async def test_shutdown_cancels_pending_warning(monkeypatch, caplog):
    """A deployment that stopped retrying must never report a late warning."""
    caplog.set_level(logging.WARNING, logger=register_version.__name__)
    install_failing_client(monkeypatch, pending_health(), succeed_after=3)
    monkeypatch.setattr(register_version, "REGISTRATION_WARNING_SECONDS", 0)
    task = asyncio.create_task(
        register_version.AionDeploymentRegisterVersionService().execute([]))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert not caplog.records


async def test_registration_refusal_is_an_immediate_error(monkeypatch, caplog):
    calls = install_failing_client(monkeypatch, graphql_errors("BAD_USER_INPUT"))

    assert not await register_version.AionDeploymentRegisterVersionService().execute([])

    assert calls["count"] == 1
    assert caplog.records[0].levelno == logging.ERROR


async def test_retrying_is_not_capped(monkeypatch):
    """An outage that outlasts any fixed number of attempts must not cost the link.

    Registration is the platform reading back an endpoint that may take a while to
    start routing, and if waiting can fix that there is no attempt at which it
    stops being able to. A cap made a restart the price of a slow tunnel.
    """
    calls = install_failing_client(
        monkeypatch, httpx.ConnectTimeout(""), succeed_after=9)

    assert await register_version.AionDeploymentRegisterVersionService().execute([])
    assert calls["count"] == 9


async def test_registration_retries_keep_the_original_runtime_identity(monkeypatch):
    """An ambiguous registration result must retry for the same runtime input."""
    version = "00000000-0000-0000-0000-000000000001"
    attempt = UUID("00000000-0000-0000-0000-000000000002")
    monkeypatch.setattr(register_version.app_settings, "version_id", version)
    monkeypatch.setattr(register_version.app_settings, "runtime_attempt_id", attempt)
    calls = []

    class FakeClient:
        async def register_version(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                monkeypatch.setattr(register_version.app_settings, "version_id", None)
                monkeypatch.setattr(register_version.app_settings, "runtime_attempt_id", None)
                raise httpx.ConnectTimeout("")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(
        register_version, "AionGqlContextClient", lambda **kwargs: FakeClient())

    assert await register_version.AionDeploymentRegisterVersionService().execute([])
    assert calls == [
        {"version_id": version, "runtime_attempt_id": str(attempt)},
        {"version_id": version, "runtime_attempt_id": str(attempt)},
    ]
