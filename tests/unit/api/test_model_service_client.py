import asyncio
import gc
import json
import logging
import subprocess
import sys
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from functools import partial
from threading import Barrier, Event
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
        "api_key": "aion-runtime-token",
    }
    assert config.litellm_kwargs() == {
        "api_base": "https://api.example.test/v1",
        "api_key": api_key,
        "extra_headers": {
            "Accept": "application/json, text/event-stream",
        },
    }
    assert "without principal attribution" not in caplog.text


@pytest.mark.parametrize("custom", [False, True])
@pytest.mark.parametrize("deployment", [False, True])
def test_shared_sync_client_pairs_each_model_with_its_own_bearer_and_attribution(monkeypatch, custom, deployment):
    from openai import OpenAI
    from aion.core.runtime.context import ForwardedAttribution

    current = ContextVar("caller")
    seen = {}
    monkeypatch.setattr("aion.api.callback_attribution.get_aion_runtime_context", current.get)

    def token():
        return "deployment" if deployment else "token-" + current.get().get_callback_attribution().carrier

    def handle(_, request):
        model = json.loads(request.content)["model"]
        seen[model] = request.headers["Authorization"], request.headers["Aion-Usage-Attribution"]
        return httpx.Response(200, json={"id": "answer", "model": model, "choices": []})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    config = model_service_client.AionModelClientConfig("https://model.test/v1", token)
    hook = partial(model_service_client.aion_model_request_hook, base_url=config.base_url)
    http = model_service_client.ModelHttpClient(event_hooks={"request": [hook]}) if custom else None
    with OpenAI(**config.openai_kwargs(http_client=http), max_retries=0) as client:
        build = client._build_request
        ready = Barrier(2, timeout=5)

        def together(*args, **kwargs):
            # Pause after OpenAI prepares both requests but before either
            # reads its Authorization header. Both would read the last key written.
            ready.wait()
            return build(*args, **kwargs)

        monkeypatch.setattr(client, "_build_request", together)

        def send(caller):
            current.set(AionRuntimeContext(callback_attribution=ForwardedAttribution(caller)))
            return client.chat.completions.create(model=caller, messages=[]).model

        with ThreadPoolExecutor(max_workers=2) as workers:
            assert list(workers.map(send, ["first", "second"])) == ["first", "second"]

    assert seen == {name: ("Bearer deployment" if deployment else f"Bearer token-{name}", name)
                    for name in ("first", "second")}


def test_concurrent_first_chat_completions(monkeypatch):
    # Other tests may already have built OpenAI's response schemas. Start
    # cold so a previous parse or a local startup override cannot hide a race.
    monkeypatch.delenv("DEFER_PYDANTIC_BUILD", raising=False)
    subprocess.run(
        [sys.executable, "-c", f"from {__name__} import _first_completions; _first_completions()"],
        check=True, timeout=30,
    )


def _first_completions():
    from openai import OpenAI

    models = ["first", "second", "third", "fourth"]
    ready = Barrier(len(models), timeout=10)

    def reply(request):
        model = json.loads(request.content)["model"]
        message = {"role": "assistant", "content": model}
        response = httpx.Response(200, json={
            "id": model, "model": model, "object": "chat.completion", "created": 1,
            "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
        })
        # Release successful responses together. Each thread must be able
        # to parse the nested choice and message on their first use.
        ready.wait()
        return response

    config = model_service_client.AionModelClientConfig("https://model.test/v1", "test")
    http = httpx.Client(transport=httpx.MockTransport(reply))
    with OpenAI(**config.openai_kwargs(http_client=http), max_retries=0) as client:
        completions = client.chat.completions

        def send(model):
            return completions.create(model=model, messages=[]).choices[0].message.content

        # Encourage switches during schema construction in this child only.
        sys.setswitchinterval(0.000005)
        with ThreadPoolExecutor(len(models)) as workers:
            assert list(workers.map(send, models)) == models


@pytest.mark.parametrize("custom", [False, True])
def test_sync_model_overrides_do_not_use_or_replace_the_dynamic_key(monkeypatch, custom):
    from openai import OpenAI

    seen = []
    tokens = iter(("first", "second"))

    def reply(_, request):
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reply)
    config = model_service_client.AionModelClientConfig("https://model.test/v1", lambda: next(tokens))
    kwargs = config.openai_kwargs(http_client=httpx.Client() if custom else None)
    with OpenAI(**kwargs, max_retries=0) as client:
        client.models.list()
        client.with_options(api_key="other").models.list()
        client.models.list(extra_headers={"Authorization": "Bearer explicit"})
        kwargs["http_client"].get(config.base_url + "/models")
        client.with_options().models.list()
    assert seen == ["Bearer first", "Bearer other", "Bearer explicit", None, "Bearer second"]


@pytest.mark.parametrize("first_key", ["first", lambda: "first"], ids=["first-hook", "existing-hook"])
def test_registering_during_send_runs_custom_hook_once_and_releases_unused_provider(first_key):
    from openai import OpenAI

    base = "https://model.test/v1"
    entered, resume = Event(), Event()
    observed, sent = [], []

    def observe(request):
        observed.append(request.headers["Authorization"])
        entered.set()
        assert resume.wait(5)

    def reply(request):
        sent.append(request.headers["Authorization"])
        return httpx.Response(200, json={"data": []})

    def temporary_config(http):
        def provider():
            return "temporary"

        config = model_service_client.AionModelClientConfig(base, provider)
        config.openai_kwargs(http_client=http)
        return weakref.ref(provider)

    with httpx.Client(transport=httpx.MockTransport(reply), event_hooks={"request": [observe]}) as http:
        config = model_service_client.AionModelClientConfig(base, first_key)
        with OpenAI(**config.openai_kwargs(http_client=http)) as client, ThreadPoolExecutor(1) as pool:
            pending = pool.submit(client.models.list)
            try:
                assert entered.wait(5)
                provider = temporary_config(http)
            finally:
                resume.set()
            pending.result()
            assert observed == sent == ["Bearer first"]
            gc.collect()
            assert provider() is None


def test_custom_model_transport_only_resolves_credentials_for_its_own_requests():
    from openai import OpenAI

    seen = []

    def reply(request):
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(200, json={"data": []})

    base = "https://model.test/v1"
    with httpx.Client(transport=httpx.MockTransport(reply)) as http:
        first = model_service_client.AionModelClientConfig(base, lambda: "first")
        second = model_service_client.AionModelClientConfig(base, lambda: "second")
        with (
            OpenAI(**first.openai_kwargs(http_client=http)) as a,
            OpenAI(**second.openai_kwargs(http_client=http)) as b,
        ):
            a.models.list()
            b.models.list()
            http.get(base + "/models")
            a.with_options(base_url="https://other.test/v1").models.list()
            a.models.list()
    assert seen == ["Bearer first", "Bearer second", None, None, "Bearer first"]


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

    assert "default_headers" not in openai_kwargs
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


async def test_managed_langchain_requests_refresh_credentials_over_extra_headers(monkeypatch):
    from langchain_openai import ChatOpenAI

    tokens = iter(("first", "second"))
    seen = []

    def reply(_, request):
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(200, json={
            "id": "mock", "object": "chat.completion", "model": "test", "created": 1712345678,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        })

    async def async_reply(transport, request):
        return reply(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reply)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_reply)
    config = model_service_client.AionModelClientConfig("https://model.test/v1", lambda: next(tokens))
    kwargs = config.langchain_openai_kwargs()
    with kwargs["http_client"]:
        async with kwargs["http_async_client"]:
            model = ChatOpenAI(model="test", **kwargs)
            extra = {"Authorization": "Bearer stale"}
            model.invoke("hello", extra_headers=extra)
            await model.ainvoke("hello", extra_headers=extra)
    assert seen == ["Bearer first", "Bearer second"]


@pytest.mark.parametrize("asynchronous", [False, True], ids=["invoke", "ainvoke"])
@pytest.mark.parametrize("configurable", [False, True], ids=["fixed", "configurable"])
@pytest.mark.parametrize("failure", ["credentials", "attribution", "daemon", "unavailable"])
async def test_langchain_retry_policy_preserves_callback_errors(monkeypatch, failure, configurable, asynchronous):
    from openai import InternalServerError

    from aion.core.exceptions import AionCredentialsNotConfiguredError, AionDaemonIdentityRequired
    from aion.core.runtime.context import ForwardedAttribution
    from aion.langgraph.authoring import models

    credentials = AionCredentialsNotConfiguredError("Missing test credentials")
    expected, token_count, request_count = {
        "credentials": (AionCredentialsNotConfiguredError, 1, 0),
        "attribution": (AionAuthenticationError, 1, 0),
        "daemon": (AionDaemonIdentityRequired, 1, 1),
        "unavailable": (InternalServerError, 3, 3),
    }[failure]
    attempts = 0
    requests = []

    def token():
        nonlocal attempts
        attempts += 1
        if failure == "credentials":
            raise credentials
        return "current-token"

    def respond(request):
        requests.append(request)
        if failure == "daemon":
            return httpx.Response(403, json={"error": {"code": "daemon_identity_required"}})
        return httpx.Response(503, headers={"retry-after-ms": "1"}, json={"error": {"message": "busy"}})

    async def respond_async(_, request):
        return respond(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, request: respond(request))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond_async)
    runtime = AionRuntimeContext(callback_attribution=ForwardedAttribution("current"))
    monkeypatch.setattr("aion.api.callback_attribution.get_aion_runtime_context", lambda: runtime)
    headers = {"Aion-Usage-Attribution": "other"} if failure == "attribution" else {}
    config = model_service_client.AionModelClientConfig("https://models.test/v1", token, default_headers=headers)
    kwargs = config.langchain_openai_kwargs()
    monkeypatch.setattr(models, "aion_openai_config", lambda: SimpleNamespace(langchain_openai_kwargs=kwargs.copy))
    with kwargs["http_client"]:
        async with kwargs["http_async_client"]:
            if configurable:
                model = models.aion_chat_model("gpt-test", configurable_fields=["model"], max_retries=2)
            else:
                model = models.aion_chat_openai("gpt-test", max_retries=2)
            with pytest.raises(expected) as caught:
                if asynchronous:
                    await model.ainvoke("Hello")
                else:
                    model.invoke("Hello")
    assert (attempts, len(requests)) == (token_count, request_count)
    if failure == "credentials":
        assert caught.value is credentials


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

@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("resource", ["chat", "responses"])
@pytest.mark.parametrize("stream", [False, True])
async def test_native_response_negotiation(monkeypatch, asynchronous, resource, stream):
    import json
    from openai import OpenAI, AsyncOpenAI
    from aion.core.runtime.context import ForwardedAttribution

    monkeypatch.setattr("aion.api.callback_attribution.get_aion_runtime_context", lambda:
                        AionRuntimeContext(callback_attribution=ForwardedAttribution("active")))
    def handle(request):
        body = json.loads(request.content)
        assert request.headers["Authorization"] == "Bearer token"
        assert request.headers["Aion-Usage-Attribution"] == "active"
        wants_stream = "text/event-stream" in request.headers["Accept"] or body.get("stream", False)
        if resource == "chat":
            part = "delta" if wants_stream else "message"
            payload = {"id": "id", "choices": [{"index": 0, part: {"role": "assistant", "content": "ok"}}]}
        elif wants_stream:
            payload = {"type": "response.output_text.delta", "delta": "ok"}
        else:
            payload = {"id": "id", "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}
        if wants_stream:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text="data: "+json.dumps(payload)+"\n\n")
        return httpx.Response(200, json=payload)
    async def handle_async(_, request):
        return handle(request)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, request: handle(request))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async)
    config = model_service_client.AionModelClientConfig("https://aion.test/v1", "token")
    def call(client):
        args = {"stream": True} if stream else {}
        if resource == "chat":
            return client.chat.completions.create(model="m", messages=[], **args)
        return client.responses.create(model="m", input="hello", **args)
    if asynchronous:
        async with AsyncOpenAI(**config.async_openai_kwargs()) as client:
            response = await call(client)
            if stream:
                response, = [item async for item in response]
    else:
        with OpenAI(**config.openai_kwargs()) as client:
            response = call(client)
            if stream:
                response, = list(response)
    if resource == "chat":
        choice = response.choices[0]
        assert (choice.delta if stream else choice.message).content == "ok"
    else:
        assert (response.delta if stream else response.output_text) == "ok"

@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("custom", [False, True])
async def test_attribution_conflict_stops_before_http(monkeypatch, asynchronous, custom):
    from functools import partial
    from openai import AsyncOpenAI, OpenAI
    from aion.core.runtime.context import ForwardedAttribution

    ctx = AionRuntimeContext(callback_attribution=ForwardedAttribution("current"))
    monkeypatch.setattr("aion.api.callback_attribution.get_aion_runtime_context", lambda: ctx)
    config = model_service_client.AionModelClientConfig("https://model.test/v1", "key")
    def forbidden(*args):
        pytest.fail("A conflicting carrier reached HTTP")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    headers = {"Aion-Usage-Attribution": "different"}
    if asynchronous:
        hook = partial(model_service_client.aion_model_async_request_hook, base_url=config.base_url)
        http = model_service_client.AsyncModelHttpClient(event_hooks={"request": [hook]}) if custom else None
        async with AsyncOpenAI(**config.async_openai_kwargs(http_client=http)) as client:
            with pytest.raises(AionAuthenticationError, match="conflicts") as failed:
                await client.responses.create(input="test", model="m", extra_headers=headers)
    else:
        hook = partial(model_service_client.aion_model_request_hook, base_url=config.base_url)
        http = model_service_client.ModelHttpClient(event_hooks={"request": [hook]}) if custom else None
        with OpenAI(**config.openai_kwargs(http_client=http)) as client:
            with pytest.raises(AionAuthenticationError, match="conflicts") as failed:
                client.chat.completions.create(model="m", messages=[], extra_headers=headers)
    assert failed.value.status_code is None


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("compressed", [False, True])
async def test_custom_transport_forwards_bearer_carrier_and_original_error(monkeypatch, asynchronous, compressed):
    import gzip
    import json
    from functools import partial
    from openai import AsyncOpenAI, OpenAI
    from aion.api.callback_errors import async_callback_response_hook, callback_response_hook
    from aion.core.exceptions import AionDaemonIdentityRequired
    from aion.core.runtime.context import ForwardedAttribution

    ctx = AionRuntimeContext(callback_attribution=ForwardedAttribution("current"))
    monkeypatch.setattr("aion.api.callback_attribution.get_aion_runtime_context", lambda: ctx)
    requests = []
    def serve(request):
        requests.append(request)
        payload = {"error": {"code": "daemon_identity_required"}}
        if compressed:
            return httpx.Response(403, headers={"content-type": "application/json", "content-encoding": "gzip"},
                                  content=gzip.compress(json.dumps(payload).encode()))
        return httpx.Response(403, json=payload)

    config = model_service_client.AionModelClientConfig("https://model.test/v1", "key")
    if asynchronous:
        http = model_service_client.AsyncModelHttpClient(transport=httpx.MockTransport(serve), event_hooks={
            "request": [partial(model_service_client.aion_model_async_request_hook, base_url=config.base_url)],
            "response": [async_callback_response_hook],
        })
        async with AsyncOpenAI(**config.async_openai_kwargs(http_client=http)) as client:
            with pytest.raises(AionDaemonIdentityRequired) as failed:
                await client.responses.create(input="hello", model="m")
    else:
        http = model_service_client.ModelHttpClient(transport=httpx.MockTransport(serve), event_hooks={
            "request": [partial(model_service_client.aion_model_request_hook, base_url=config.base_url)],
            "response": [callback_response_hook],
        })
        with OpenAI(**config.openai_kwargs(http_client=http)) as client:
            with pytest.raises(AionDaemonIdentityRequired) as failed:
                client.chat.completions.create(model="m", messages=[])
    assert failed.value.response.status_code == 403
    assert failed.value.response.json() == {"error": {"code": "daemon_identity_required"}}
    if compressed:
        assert failed.value.response.headers["content-encoding"] == "gzip"
    assert http.is_closed
    assert [(r.headers["Authorization"], r.headers["Aion-Usage-Attribution"]) for r in requests] == [
        ("Bearer key", "current")]
