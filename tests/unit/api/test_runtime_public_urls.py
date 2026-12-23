"""The SDK discovery operation uses Version credentials and preserves missing targets."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from aion.api.gql import AionGqlClient
from aion.api.gql.generated.graphql_client.exceptions import GraphQLClientGraphQLMultiError
from aion.core.runtime.context.registry import http_callback_scope


@pytest.mark.parametrize("stable,alias", [(None, None), ("https://app.example/d", None),
                                           (None, "https://stable.example")])
async def test_version_lookup_isolated_from_the_invocation_and_renews_tokens(stable, alias):
    async def run(identity):
        calls = []

        def reply(request):
            calls.append(request.headers["authorization"])
            assert request.url == httpx.URL("https://api.example/graphql")
            assert "Aion-Usage-Attribution" not in request.headers
            body = json.loads(request.content)
            assert body["operationName"] == "RuntimePublicUrls"
            assert not body["variables"]
            assert "deploymentProxyUrl" in body["query"] and "versionProxyUrl" in body["query"]
            data = {"deploymentPreviewUrl": stable, "deploymentDirectUrl": alias,
                    "deploymentProxyUrl": "https://app-stable.example" if stable else None,
                    "versionProxyUrl": f"https://app-stable-{identity}.example",
                    "versionPreviewUrl": f"https://app.example/{identity}",
                    "versionDirectUrl": f"https://{identity}.example/team"}
            if len(calls) == 3:
                return httpx.Response(200, json={"errors": [{"message": "Denied"}]})
            return httpx.Response(200, json={"data": {"runtimePublicUrls": data if len(calls) == 1 else None}})

        manager = AsyncMock()
        manager.get_token.side_effect = ["initial", identity, "new", "expired"]
        sdk = await AionGqlClient(identity, "test-secret", manager, "https://api.example/graphql",
                                  "wss://api.example/ws").initialize()
        await sdk.client.http_client.aclose()
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            sdk.client.http_client = client
            with http_callback_scope("opaque", rejected=False):
                urls = await sdk.get_runtime_public_urls()
                assert urls.deployment_preview_url == stable
                assert urls.deployment_direct_url == alias
                assert urls.deployment_proxy_url == ("https://app-stable.example" if stable else None)
                assert urls.version_proxy_url == f"https://app-stable-{identity}.example"
                assert urls.version_direct_url == f"https://{identity}.example/team"
                assert await sdk.get_runtime_public_urls() is None
                with pytest.raises(GraphQLClientGraphQLMultiError):
                    await sdk.get_runtime_public_urls()
            assert calls == [f"Bearer {identity}", "Bearer new", "Bearer expired"]

    await run("one")
    await run("two")
