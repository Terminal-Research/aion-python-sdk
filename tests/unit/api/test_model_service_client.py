import asyncio
import logging
from contextvars import ContextVar
from types import SimpleNamespace

import httpx
import pytest

from aion.api import aion_openai_config
from aion.api.exceptions import AionAuthenticationError
from aion.api.http.jwt_manager import AionRefreshingJWTManager
from aion.core.runtime.context import AionRuntimeContext
import aion.api.model_service_client as model_service_client


class FakeSyncJWTManager:
    def __init__(self, token="jwt-token"):
        self.token = token
        self.calls = 0

    def get_token_sync(self):
        self.calls += 1
        return self.token


def test_openai_config_is_available_from_package_and_module():
    assert aion_openai_config is model_service_client.aion_openai_config


def test_builds_model_base_url(monkeypatch):
    monkeypatch.setattr(
        model_service_client,
        "api_settings",
        SimpleNamespace(http_url="https://api.example.test"),
    )

    assert model_service_client.aion_model_base_url() == (
        "https://api.example.test/v1"
    )


def test_model_api_key_uses_configured_jwt_manager():
    jwt_manager = FakeSyncJWTManager("jwt-token")

    assert model_service_client.aion_model_api_key(jwt_manager) == "jwt-token"
    assert jwt_manager.calls == 1


def test_model_api_key_provider_refreshes_on_each_call():
    jwt_manager = FakeSyncJWTManager("jwt-token")
    provider = model_service_client.aion_model_api_key_provider(jwt_manager)

    assert provider() == "jwt-token"
    assert provider() == "jwt-token"
    assert jwt_manager.calls == 2


def test_refreshing_jwt_manager_supports_sync_token_provider(
    valid_jwt_token,
    configured_auth,
):
    class FakeHttpClient:
        def __init__(self):
            self.calls = 0

        def authenticate_sync(self):
            self.calls += 1
            return {"accessToken": valid_jwt_token}

    jwt_manager = AionRefreshingJWTManager()
    jwt_manager._client = FakeHttpClient()

    assert jwt_manager.get_token_sync() == valid_jwt_token
    assert jwt_manager.get_token_sync() == valid_jwt_token
    assert jwt_manager._client.calls == 1


def test_model_api_key_raises_when_jwt_cannot_be_resolved():
    jwt_manager = FakeSyncJWTManager(None)

    with pytest.raises(AionAuthenticationError):
        model_service_client.aion_model_api_key(jwt_manager)


def test_builds_openai_compatible_kwargs(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="aion.api.model_service_client")
    monkeypatch.setattr(
        model_service_client,
        "api_settings",
        SimpleNamespace(
            client_id="client-id",
            client_secret="secret",
            http_url="https://api.example.test",
        ),
    )

    config = model_service_client.aion_openai_config()
    api_key = config.api_key
    assert callable(api_key)

    kwargs = config.openai_kwargs()
    kwargs.pop("http_client").close()
    assert kwargs == {
        "base_url": "https://api.example.test/v1",
        "api_key": api_key,
        "default_headers": {
            "Accept": "application/json, text/event-stream",
        },
    }
    assert config.litellm_kwargs() == {
        "api_base": "https://api.example.test/v1",
        "api_key": api_key,
        "extra_headers": {
            "Accept": "application/json, text/event-stream",
        },
    }
    assert "without principal attribution" not in caplog.text


def test_static_kwargs_do_not_resolve_request_attribution(monkeypatch):
    config = model_service_client.AionModelClientConfig(
        base_url="https://api.example.test/v1",
        api_key="jwt-token",
    )

    def fail_if_called():
        pytest.fail("request context should not be read for static kwargs")

    monkeypatch.setattr(
        "aion.api.callback_attribution.get_aion_runtime_context", fail_if_called
    )

    openai_kwargs = config.openai_kwargs()
    openai_kwargs["http_client"].close()
    litellm_kwargs = config.litellm_kwargs()

    assert openai_kwargs["default_headers"] == {
        "Accept": "application/json, text/event-stream",
    }
    # The model service answers a streamed call only to a client that accepts
    # an event stream, whichever client library sends it.
    assert litellm_kwargs["extra_headers"] == {
        "Accept": "application/json, text/event-stream",
    }


def test_langchain_kwargs_add_request_scoped_clients(monkeypatch):
    api_key_provider = lambda: "fresh-jwt"
    config = model_service_client.AionModelClientConfig(
        base_url="https://api.example.test/v1",
        api_key=api_key_provider,
    )
    kwargs = config.langchain_openai_kwargs()
    assert kwargs["api_key"] == "aion-runtime-token"
    assert isinstance(kwargs["http_client"], httpx.Client)
    assert isinstance(kwargs["http_async_client"], httpx.AsyncClient)
    kwargs["http_client"].close()
    asyncio.run(kwargs["http_async_client"].aclose())


@pytest.mark.parametrize("key", ["Aion-Principal-Selector", "aion-principal-selector"])
def test_model_rejects_retired_header_even_with_carrier(key):
    with pytest.raises(AionAuthenticationError, match="do not accept a principal selector"):
        model_service_client.aion_model_request_headers(
            {key: "aion://agent/identity/old", "Aion-Usage-Attribution": "opaque"}
        )


def test_carrierless_model_request_defers_attribution_to_the_api(monkeypatch):
    monkeypatch.setattr("aion.api.callback_attribution.get_aion_runtime_context",
                        lambda: AionRuntimeContext())
    assert model_service_client.aion_model_request_headers() == {}


def test_model_allows_self_initiated_work_without_an_inbound_request(monkeypatch):
    monkeypatch.setattr("aion.api.callback_attribution.get_aion_runtime_context", lambda: None)
    assert model_service_client.aion_model_request_headers() == {}


@pytest.mark.parametrize("key", ["Aion-Usage-Attribution", "aion-usage-attribution"])
def test_model_forwards_opaque_carrier_without_selector(key):
    existing = {key: "opaque", "X-Request-ID": "request-1"}
    assert model_service_client.aion_model_request_headers(existing) == {
        "Aion-Usage-Attribution": "opaque", "X-Request-ID": "request-1",
    }
    assert existing == {key: "opaque", "X-Request-ID": "request-1"}


def test_model_explicit_carrier_cannot_override_provider():
    with pytest.raises(AionAuthenticationError, match="Conflicting"):
        model_service_client.aion_model_request_headers(
            {"Aion-Usage-Attribution": "other"},
            usage_attribution_provider=lambda: "current",
        )


def test_model_http_client_refreshes_credentials_and_scope_per_request(monkeypatch):
    from aion.core.runtime.context import AionRuntimeContext, ForwardedAttribution
    contexts = iter(
        AionRuntimeContext(callback_attribution=ForwardedAttribution(value))
        for value in ("first", "second")
    )
    monkeypatch.setattr(
        "aion.api.callback_attribution.get_aion_runtime_context", lambda: next(contexts)
    )
    tokens = iter(["version-1", "version-2"])
    with model_service_client._aion_model_http_client(lambda: next(tokens), "https://api.example.test") as client:
        requests = [
            client.build_request("POST", "https://api.example.test/v1/chat/completions")
            for _ in range(2)
        ]
        for request in requests:
            for hook in client.event_hooks["request"]:
                hook(request)
    for request, token, carrier in zip(requests, ("version-1", "version-2"), ("first", "second")):
        assert request.headers["Authorization"] == f"Bearer {token}"
        assert request.headers["Aion-Usage-Attribution"] == carrier
        assert "Aion-Principal-Selector" not in request.headers


def test_graphql_model_principal_normalization_remains_lenient(caplog):
    caplog.set_level(logging.ERROR, logger="aion.api.model_service_client")
    assert model_service_client.aion_model_principal_selector_value(
        "aion://agent/environment/env-id"
    ) is None
    assert "environment selector will not be sent" in caplog.text


@pytest.mark.parametrize("async_client", [False, True])
async def test_raw_client_scopes_each_send_and_translates_callback_errors(monkeypatch, async_client):
    from openai import AsyncOpenAI, OpenAI
    from aion.core.exceptions import AionDaemonIdentityRequired
    from aion.core.runtime.context import ForwardedAttribution

    current = ContextVar("test_carrier", default=None)
    monkeypatch.setattr("aion.api.callback_attribution.get_aion_runtime_context", current.get)
    seen = []
    def handle(request):
        seen.append((request.url.host, request.headers.get("Aion-Usage-Attribution"),
                     request.headers.get("Authorization")))
        if request.url.host == "elsewhere.test":
            return httpx.Response(200, json={"data": []})
        if current.get() is None:
            return httpx.Response(403, json={"error": {"code": "daemon_identity_required"}})
        return httpx.Response(307, headers={"Location": "https://elsewhere.test/models"})

    async def handle_async(_, request):
        await asyncio.sleep(0)
        return handle(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, req: handle(req))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async)
    config = model_service_client.AionModelClientConfig("https://model.test/v1", "token")
    def context(carrier):
        return AionRuntimeContext(callback_attribution=ForwardedAttribution(carrier))

    if async_client:
        async with AsyncOpenAI(**config.async_openai_kwargs()) as client:
            async def run(carrier):
                current.set(context(carrier))
                await client.models.list()
            await asyncio.gather(run("first"), run("second"))
            with pytest.raises(AionDaemonIdentityRequired):
                await client.responses.create(model="m", input="test")
    else:
        with OpenAI(**config.openai_kwargs()) as client:
            for carrier in ("first", "second"):
                current.set(context(carrier))
                client.models.list()
            current.set(None)
            with pytest.raises(AionDaemonIdentityRequired):
                client.chat.completions.create(model="m", messages=[])
    assert [row[1] for row in seen if row[0] == "model.test"] == ["first", "second", None]
    assert [row for row in seen if row[0] == "elsewhere.test"] == [("elsewhere.test", None, None)] * 2


async def test_custom_http_clients_allocate_no_other_pool(monkeypatch):
    config = model_service_client.AionModelClientConfig("https://model.test/v1", "key")
    with httpx.Client() as sync:
        async with httpx.AsyncClient() as asynchronous:
            monkeypatch.setattr(model_service_client, "_aion_model_http_client", lambda *a: pytest.fail("unused pool"))
            monkeypatch.setattr(model_service_client, "_aion_model_async_http_client", lambda *a: pytest.fail("unused pool"))
            assert config.openai_kwargs(http_client=sync)["http_client"] is sync
            assert config.async_openai_kwargs(http_client=asynchronous)["http_client"] is asynchronous
