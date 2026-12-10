"""Exercise real SDK transports against local, provider-free callback endpoints.

The server implements the backend's published error/wire shapes, not its
authorization logic; Scala ingress/controller tests cover that separate boundary.
No database or user server is used by this suite.
"""

import asyncio
import json
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import uvicorn
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, Response, StreamingResponse
from a2a.server.agent_execution import RequestContext
from a2a.server.context import ServerCallContext
from a2a.types import Message, Part, Role, SendMessageRequest, Task, TaskState, TaskStatus

from aion.api import AionFileClient, CapabilitySubject
from aion.api.gql.client import AionGqlClient
from aion.api.gql.generated.graphql_client import (
    A2AJsonRpcRequestGQLInput, A2AServiceParameterGQLInput,
    A2AServiceParametersGQLInput, GqlClient, REPORT_SKILL_INSTALLATION_GQL,
)
from aion.api.model_service_client import _aion_model_async_http_client
from aion.core.constants import AION_USAGE_ATTRIBUTION_HEADER, USAGE_ATTRIBUTION_EXTENSION_URI_V1
from aion.core.exceptions import AionAuthenticationError, AionDaemonIdentityRequired
from aion.core.principal import Principal
from aion.core.runtime.context import AionRuntimeContext, AionRuntimeContextRegistry, ForwardedAttribution
from aion.mcp import aion_mcp_endpoint
from aion.server.agent.execution.context.providers import RequestScopeRuntimeContextProvider
from aion.server.agent.execution.scope import init_execution_scope, clear_execution_scope
from aion.server.auth import Assurance, AuthenticatedCaller, CallerCredentials, CredentialKind
from aion.server.files.storage import FileUpload, UploadContext, UploadReceipt
from aion.server.files.storage.backends.aion import AionFileStorageBackend
from tests.support.executors import FakeFrameworkExecutor, request_executor


class VersionToken:
    async def get_token(self):
        return "version-token"


@pytest.fixture
def api():
    app = FastAPI()
    state = SimpleNamespace(requests=[], subscriptions=[], catalog=[], failure=False,
                            stream_error=False, grant_number=0, content=b"")
    details = {"code": "daemon_identity_required", "resourceType": "Deployment",
               "resourceId": "deployment-1", "retryable": False}

    @app.api_route("/{path:path}", methods=["POST", "PUT"])
    async def callback(request: Request, path: str):
        await request.body()
        state.requests.append((path, dict(request.headers)))
        if path == "graphql":
            payload = await request.json()
            assert payload["operationName"] == "ReportSkillInstallation"
            state.catalog.append(("http", request.headers.get(AION_USAGE_ATTRIBUTION_HEADER), payload["variables"]))
            return {"data": {"reportSkillInstallation": True}}
        if state.stream_error:
            async def events():
                error = {"message": "Select a daemon", "type": "configuration_error",
                         "code": "daemon_identity_required"}
                prefix = "event: error\n" if path == "v1/responses" else ""
                yield prefix + "data: " + json.dumps({"error": error}) + "\n\n"
            return StreamingResponse(events(), media_type="text/event-stream")
        if state.failure:
            error = {"code": -32600, "data": details} if path == "mcp" else details
            return JSONResponse({"error": error}, status_code=409)
        if path == "files":
            form = await request.form()
            state.content = await form["file"].read()
        if path == "files/file-1/versions/version-1/grants":
            state.grant_number += 1
            return {
                "id": "file-1", "versionId": "version-1",
                "url": state.url + "/files/file-1/versions/version-1/content?grant="
                       + str(state.grant_number),
                "accessExpiresAt": "2099-01-01T00:00:00Z",
                "retentionExpiresAt": None,
            }
        return {"id": "file-1", "versionId": "version-1", "ok": True}

    @app.get("/files/file-1/versions/version-1/content")
    async def content(request: Request):
        if request.query_params.get("grant") != str(state.grant_number):
            return Response(status_code=410)
        assert "authorization" not in request.headers
        return Response(state.content, media_type="application/octet-stream")

    @app.websocket("/ws/graphql")
    async def graphql(ws: WebSocket):
        await ws.accept(subprotocol="graphql-transport-ws")
        assert (await ws.receive_json())["type"] == "connection_init"
        await ws.send_json({"type": "connection_ack"})
        subscribe = await ws.receive_json()
        assert subscribe["type"] == "subscribe"
        state.subscriptions.append(
            (ws.query_params.get("token"), subscribe["payload"]["variables"])
        )
        if subscribe["payload"]["operationName"] == "ReportSkillInstallation":
            state.catalog.append(("ws", ws.headers.get(AION_USAGE_ATTRIBUTION_HEADER), subscribe["payload"]["variables"]))
            await ws.send_json({"type": "next", "id": subscribe["id"],
                                "payload": {"data": {"reportSkillInstallation": True}}})
            await ws.send_json({"type": "complete", "id": subscribe["id"]})
            await ws.close()
            return
        result = (
            {"__typename": "A2AJsonRpcErrorResponseGQL", "errorId": "test",
             "error": {"code": 1100, "message": "Assign a daemon", "data": details}}
            if state.failure else
            {"__typename": "A2AJsonRpcSuccessResponseGQL", "id": "test", "result": {"ok": True}}
        )
        await ws.send_json({
            "type": "next", "id": subscribe["id"],
            "payload": {"data": {"a2aRpc": result}},
        })
        await ws.send_json({"type": "complete", "id": subscribe["id"]})
        await ws.close()

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    state.url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started, "Local callback stub did not start"
        yield state
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
        assert not thread.is_alive(), "Local callback stub did not stop"


@pytest.fixture(autouse=True)
def execution_scope():
    provider = RequestScopeRuntimeContextProvider()
    previous = AionRuntimeContextRegistry._provider
    AionRuntimeContextRegistry.set_provider(provider)
    provider.set_current_context(None)
    init_execution_scope()
    try:
        yield
    finally:
        provider.set_current_context(None)
        AionRuntimeContextRegistry._provider = previous
        clear_execution_scope()


async def gql_client(api):
    client = AionGqlClient(
        client_id="client", client_secret="secret", jwt_manager=VersionToken(),
        gql_url=api.url + "/graphql",
        ws_url=api.url.replace("http:", "ws:") + "/ws/graphql",
    )
    await client.initialize()
    return client


async def test_catalog_attribution_is_operation_scoped_on_http_and_websocket(api):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    client = (await gql_client(api)).client
    client.tracer = provider.get_tracer("catalog-test")
    occurred = "2026-12-03T00:00:00Z"

    async def send(operation, carrier):
        AionRuntimeContextRegistry.set_current_context(AionRuntimeContext(
            callback_attribution=ForwardedAttribution(carrier) if carrier else None))
        result = await client.report_skill_installation("skill", "release", operation, occurred)
        assert result.report_skill_installation
        variables = {"skillId": "skill", "releaseId": "release",
                     "operationId": operation, "occurredAt": occurred}
        received = [item async for item in client.execute_ws(
            REPORT_SKILL_INSTALLATION_GQL, "ReportSkillInstallation", variables)]
        assert received == [{"reportSkillInstallation": True}]

    try:
        await asyncio.gather(send("one", "signed-one"), send("two", "signed-two"), send("self", None))
        for transport in ("http", "ws"):
            calls = [(header, variables) for kind, header, variables in api.catalog if kind == transport]
            assert len(calls) == 3 and all(header is None for header, _ in calls)
            assert {v["operationId"]: v.get("usageAttribution") for _, v in calls} == {
                "one": "signed-one", "two": "signed-two", "self": None,
            }
        spans = exporter.get_finished_spans()
        assert spans
        assert all("signed-one" not in span.to_json() and "signed-two" not in span.to_json() for span in spans)
    finally:
        await client.http_client.aclose()
        provider.shutdown()


async def test_catalog_preserves_explicit_http_headers_and_rejects_conflicts(api):
    client = (await gql_client(api)).client
    AionRuntimeContextRegistry.set_current_context(AionRuntimeContext(
        callback_attribution=ForwardedAttribution("signed-one")))
    args = ("skill", "release", "op", "2026-12-03T00:00:00Z")
    headers = {AION_USAGE_ATTRIBUTION_HEADER: "signed-one"}
    try:
        await client.report_skill_installation(*args, headers=headers)
        with pytest.raises(AionAuthenticationError):
            await client.report_skill_installation(*args, headers=headers, usage_attribution="signed-one")
        with pytest.raises(AionAuthenticationError):
            await client.report_skill_installation(*args, usage_attribution="signed-other")
        with pytest.raises(AionAuthenticationError):
            await client.report_skill_installation(*args, usage_attribution="  ")
        with pytest.raises(AionAuthenticationError):
            await anext(client.execute_ws(REPORT_SKILL_INSTALLATION_GQL, additional_headers=headers))
        client.ws_connection_init_payload = {"headers": headers}
        with pytest.raises(AionAuthenticationError):
            await anext(client.execute_ws(REPORT_SKILL_INSTALLATION_GQL))
        assert not api.subscriptions
        assert len(api.catalog) == 1
        assert api.catalog[0][1] == "signed-one" and "usageAttribution" not in api.catalog[0][2]
        # A separately constructed client can talk to another server during a turn.
        async with GqlClient(url=api.url + "/graphql") as raw:
            await raw.report_skill_installation(*args)
            await raw.report_skill_installation(*args, usage_attribution="explicit")
        assert "usageAttribution" not in api.catalog[1][2]
        assert api.catalog[2][2]["usageAttribution"] == "explicit"
    finally:
        await client.http_client.aclose()


async def test_artifact_delivery_and_explicit_fresh_grant_over_real_http(api):
    """Recipients need only the grant, which the stored address does not carry; refresh uses Version credentials and IDs.

    This is transport-contract coverage. Real grant persistence, expiration and
    object cleanup are exercised by the backend's disposable lifecycle suite.
    """
    import httpx

    async with AionFileClient(jwt_manager=VersionToken(), base_url=api.url) as files:
        backend = AionFileStorageBackend(files, backoff_seconds=0)
        receipt = await backend.store(FileUpload(b"recipient bytes"),
            context=UploadContext(usage_attribution="opaque-forwarded"))
        assert isinstance(receipt, UploadReceipt)
        assert receipt.retention_expires_at is None
        assert receipt.uri == api.url + "/files/file-1/versions/version-1/content"
        async with httpx.AsyncClient() as recipient:
            assert (await recipient.get(receipt.uri)).status_code == 410
            assert (await recipient.get(receipt.link)).content == b"recipient bytes"
            api.grant_number += 1  # Invalidate the fixture's first capability.
            assert (await recipient.get(receipt.link)).status_code == 410
            fresh = await files.create_read_grant(receipt.file_id, receipt.version_id,
                usage_attribution="opaque-forwarded")
            assert (await recipient.get(fresh["url"])).content == b"recipient bytes"
        paths = [path for path, _ in api.requests]
        assert paths.count("files") == 1
        assert paths.count("files/file-1/versions/version-1/grants") == 2
        for _, headers in api.requests:
            assert headers["authorization"] == "Bearer version-token"
            assert headers["aion-usage-attribution"] == "opaque-forwarded"


def incoming(number, resume):
    principal = Principal("AnonymousSession", f"00000000-0000-0000-0000-{number:012d}")
    caller = AuthenticatedCaller(
        principal, credential=CredentialKind.SESSION,
        assurance=Assurance.SESSION, issuer="aion.io", claims={},
    )
    call = ServerCallContext(state={"auth": CallerCredentials(caller)})
    if number == 1:
        call.state["headers"] = {AION_USAGE_ATTRIBUTION_HEADER: "opaque-forwarded"}
        call.requested_extensions = {USAGE_ATTRIBUTION_EXTENSION_URI_V1}
    message = Message(
        message_id=f"message-{number}", context_id=f"context-{number}",
        role=Role.ROLE_USER, parts=[Part(text="hello")],
    )
    task = Task(
        id=f"task-{number}", context_id=message.context_id,
        status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
    ) if resume else None
    return RequestContext(
        call_context=call, request=SendMessageRequest(message=message), task=task,
    )


@pytest.mark.parametrize("resume", [False, True])
async def test_all_clients_keep_concurrent_execution_attribution(api, resume):
    gql = await gql_client(api)
    barrier = asyncio.Event()
    started = []

    async def stream(context):
        started.append(context)
        if len(started) == 3:
            barrier.set()
        await barrier.wait()
        async with _aion_model_async_http_client(VersionToken().get_token, api.url) as model:
            response = await model.post(api.url + "/v1/chat/completions", json={})
            assert response.status_code == 200
        endpoint = await aion_mcp_endpoint(jwt_manager=VersionToken(), base_url=api.url)
        factory = endpoint.as_langchain_config()["httpx_client_factory"]
        async with factory(headers=dict(endpoint.headers)) as mcp:
            assert (await mcp.post(api.url + "/mcp", json={})).status_code == 200
        async with AionFileClient(jwt_manager=VersionToken(), base_url=api.url) as files:
            await files.create_agent_artifact(
                b"content", organization_id="org-1",
                file_name="x.txt",
            )
            await files.replace(
                "file-1", b"updated", expected_version_id="version-1",
                expected_revision=1, file_name="x.txt",
            )
        responses = [chunk async for chunk in gql.a2a_stream(
            A2AJsonRpcRequestGQLInput(jsonrpc="2.0", method="message/send"),
            target=CapabilitySubject.environment("env-1"))]
        assert len(responses) == 1
        if False:
            yield

    worker = request_executor(FakeFrameworkExecutor(stream=stream))
    try:
        async def self_initiated():
            async for _ in stream(None):
                pass

        await asyncio.wait_for(asyncio.gather(
            worker.execute(incoming(1, resume), AsyncMock()),
            worker.execute(incoming(2, resume), AsyncMock()),
            self_initiated(),
        ), timeout=20)
    finally:
        await gql.client.http_client.aclose()
    assert AionRuntimeContextRegistry.get_current_context() is None
    assert len(api.requests) == 12
    assert all("aion-caller-id" not in headers for _, headers in api.requests)
    for _, headers in api.requests:
        assert headers["authorization"] == "Bearer version-token"
        assert "aion-principal-selector" not in headers
        assert (headers.get("aion-caller-id"), headers.get("aion-usage-attribution")) in (
            (None, "opaque-forwarded"), (None, None))
    assert sum("aion-caller-id" not in headers and "aion-usage-attribution" not in headers
               for _, headers in api.requests) == 8
    assert len(api.subscriptions) == 3
    assert sum(variables["serviceParameters"] is None
               for _, variables in api.subscriptions) == 2
    for token, variables in api.subscriptions:
        assert token == "version-token"
        assert variables["principal"] is None
        if variables["serviceParameters"] is None:
            continue
        pairs = variables["serviceParameters"]["additional"]
        assert pairs == [{"key": "Aion-Usage-Attribution", "value": "opaque-forwarded"}]


@pytest.mark.parametrize("client_kind", ["model", "mcp", "file", "a2a"])
@pytest.mark.parametrize("self_initiated", [False, True])
async def test_missing_daemon_is_typed_without_retries(api, client_kind, self_initiated):
    api.failure = True
    AionRuntimeContextRegistry.set_current_context(None if self_initiated else AionRuntimeContext(
        callback_attribution=None
    ))
    with pytest.raises(AionDaemonIdentityRequired) as caught:
        if client_kind == "model":
            async with _aion_model_async_http_client(VersionToken().get_token, api.url) as client:
                await client.post(api.url + "/v1/chat/completions", json={})
        elif client_kind == "mcp":
            endpoint = await aion_mcp_endpoint(jwt_manager=VersionToken(), base_url=api.url)
            factory = endpoint.as_langchain_config()["httpx_client_factory"]
            async with factory(headers=dict(endpoint.headers)) as client:
                await client.post(api.url + "/mcp", json={})
        elif client_kind == "file":
            async with AionFileClient(jwt_manager=VersionToken(), base_url=api.url) as client:
                await client.create_agent_artifact(
                    b"content", organization_id="org-1",
                    file_name="x.txt",
                )
        else:
            client = await gql_client(api)
            try:
                async for _ in client.a2a_stream(
                    A2AJsonRpcRequestGQLInput(jsonrpc="2.0", method="message/send"),
                    target=CapabilitySubject.environment("env-1"),
                ):
                    pytest.fail("A missing daemon must not yield a successful result")
            finally:
                await client.client.http_client.aclose()
    assert caught.value.code == "daemon_identity_required"
    assert caught.value.retryable is False
    assert len(api.requests) + len(api.subscriptions) == 1


@pytest.mark.parametrize("adapter", ["langchain", "langchain-responses", "adk"])
async def test_model_adapters_preserve_http_200_stream_errors(api, monkeypatch, adapter):
    """Public framework helpers translate an SSE error, not just HTTP failures."""
    from aion.api.model_service_client import AionModelClientConfig

    api.stream_error = True
    AionRuntimeContextRegistry.set_current_context(AionRuntimeContext(
        callback_attribution=None))
    config = AionModelClientConfig(base_url=api.url + "/v1", api_key="version-token")
    with pytest.raises(AionDaemonIdentityRequired) as caught:
        if adapter == "adk":
            import openai
            from google.adk.models.llm_request import LlmRequest
            from google.genai import types
            from aion.adk.authoring import models

            monkeypatch.setattr(models, "aion_openai_config", lambda: config)
            monkeypatch.setattr(models, "aion_model_api_key", lambda: "version-token")
            async with openai.AsyncOpenAI(base_url=config.base_url,
                api_key="version-token", max_retries=0) as upstream:
                model = models.aion_lite_llm("openai/test-model", client=upstream)
                request = LlmRequest(contents=[types.Content(role="user",
                    parts=[types.Part(text="hello")])])
                async for _ in model.generate_content_async(request, stream=True):
                    pytest.fail("Missing configuration must not produce output")
        else:
            from aion.langgraph.authoring import models

            monkeypatch.setattr(models, "aion_openai_config", lambda: config)
            model = models.aion_chat_openai("test-model",
                use_responses_api=adapter == "langchain-responses")
            try:
                async for _ in model.astream("hello"):
                    pytest.fail("Missing configuration must not produce output")
            finally:
                model.root_client.close()
                await model.root_async_client.close()
    assert caught.value.retryable is False
    assert len(api.requests) == 1
    _, headers = api.requests[0]
    assert headers["authorization"] == "Bearer version-token"
    assert "aion-caller-id" not in headers


@pytest.mark.parametrize("carrier", [None, "opaque-forwarded"])
async def test_model_transport_strips_retired_caller_before_sending(api, carrier):
    headers = [("Aion-Caller-Id", "untrusted"), ("aion-caller-id", "")]
    if carrier:
        headers.append((AION_USAGE_ATTRIBUTION_HEADER, carrier))
    async with _aion_model_async_http_client(VersionToken().get_token, api.url) as model:
        response = await model.post(api.url + "/v1/chat/completions",
                                    json={}, headers=headers)
    assert response.status_code == 200
    sent = api.requests[-1][1]
    assert "aion-caller-id" not in sent
    assert sent.get("aion-usage-attribution") == carrier
    assert sent["authorization"] == "Bearer version-token"


@pytest.mark.parametrize("carrier", [None, "opaque-forwarded"])
async def test_graphql_transport_strips_retired_caller_parameters(api, carrier):
    pairs = [("Aion-Caller-Id", ""), ("AION-CALLER-ID", "untrusted")]
    if carrier:
        pairs.append((AION_USAGE_ATTRIBUTION_HEADER, carrier))
    client = await gql_client(api)
    try:
        responses = [chunk async for chunk in client.a2a_stream(
            A2AJsonRpcRequestGQLInput(jsonrpc="2.0", method="message/send"),
            target=CapabilitySubject.environment("env-1"),
            service_parameters=A2AServiceParametersGQLInput(additional=[
                A2AServiceParameterGQLInput(key=key, value=value)
                for key, value in pairs
            ]))]
        assert len(responses) == 1
    finally:
        await client.client.http_client.aclose()
    parameters = api.subscriptions[-1][1]["serviceParameters"]
    sent = {item["key"]: item["value"] for item in parameters["additional"]}
    assert sent == ({AION_USAGE_ATTRIBUTION_HEADER: carrier} if carrier else {})
