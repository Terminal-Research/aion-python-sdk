"""Link construction uses the running agent and exactly the requested base."""

import asyncio
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from aion.core.exceptions import PublicUrlUnavailableError
from aion.core.runtime import AionRuntimeContext, public_url
from aion.core.runtime.public_urls import bind_public_urls, unbind_public_urls
from aion.server.core.app import public_urls as server


def _bases(stable="https://app.example/preview/d/http", alias="https://stable.example"):
    return SimpleNamespace(deployment_preview_url=stable, deployment_direct_url=alias,
                           deployment_proxy_url="https://app-stable.example" if stable else None,
                           version_proxy_url="https://app-pin.example",
                           version_preview_url="https://app.example/preview/d/v/http",
                           version_direct_url="https://server.example/team/")


@pytest.fixture
def resolver(monkeypatch):
    monkeypatch.setattr(server, "api_settings", SimpleNamespace(
        client_id="first", gql_url="https://api.example/graphql", has_credentials=True))
    discover = AsyncMock(return_value=_bases())
    monkeypatch.setattr(server, "_discover", discover)
    current = server.RuntimePublicUrls("sales & support")
    bind_public_urls(current)
    try:
        yield discover
    finally:
        unbind_public_urls(current)


async def test_concurrent_calls_on_both_surfaces_and_exact_encoded_paths(resolver):
    path = "/reports/a%20b/é.pdf/?part=1&part=2#page=4"
    suffix = "/agents/sales%20%26%20support/reports/a%20b/%C3%A9.pdf/?part=1&part=2#page=4"
    urls = await asyncio.gather(
        public_url(path), AionRuntimeContext().public_url(path, target="version"),
        public_url(path, mode="proxy"), AionRuntimeContext().public_url(path, mode="proxy", target="version"),
        public_url(path, mode="direct"), public_url(path, target="version", mode="direct"))
    assert urls == [base + suffix for base in (
        "https://app.example/preview/d/http", "https://app.example/preview/d/v/http",
        "https://app-stable.example", "https://app-pin.example",
        "https://stable.example", "https://server.example/team")]
    resolver.assert_awaited_once()


async def test_proxy_waits_for_stable_but_the_version_link_works_before_promotion(resolver):
    resolver.side_effect = [_bases(None, None), _bases(None, None), _bases(alias=None)]
    assert (await public_url("report", target="version", mode="proxy")).startswith("https://app-pin.example/")
    with pytest.raises(PublicUrlUnavailableError, match="deployment proxy"):
        await public_url("report", mode="proxy")
    assert (await public_url("report", mode="proxy")).startswith("https://app-stable.example/")


async def test_disabled_proxy_does_not_substitute_a_preview_or_direct_url(resolver):
    unavailable = _bases()
    unavailable.version_proxy_url = unavailable.deployment_proxy_url = None
    resolver.return_value = unavailable
    for target in ("deployment", "version"):
        with pytest.raises(PublicUrlUnavailableError, match=f"{target} proxy"):
            await public_url("report", mode="proxy", target=target)
    assert (await public_url("report")).startswith("https://app.example/preview/")


async def test_registration_failure_and_missing_stable_retry_without_fallback(resolver):
    resolver.side_effect = [RuntimeError("private"), None, _bases(None, None), _bases(alias=None), _bases()]
    for kwargs in [{}, {}, {}, {"mode": "direct"}]:
        with pytest.raises(PublicUrlUnavailableError, match="deployment") as error:
            await public_url("a", **kwargs)
        assert "private" not in str(error.value)
    assert (await public_url("a", mode="direct")).startswith("https://stable.example/")


@pytest.mark.parametrize(
    ("prefix", "portal"), [("", "app.aion.to"), ("staging-", "app-staging.aion.to")]
)
async def test_domain_move_refreshes_stable_and_pinned_bases_independently(resolver, monkeypatch, prefix, portal):
    now = 0
    monkeypatch.setattr(server, "monotonic", lambda: now)
    preview = f"https://{portal}/preview/deployments/d"
    app = f"https://{prefix}app-{'a' * 25}.aionapp.ai"
    pinned = f"https://{prefix}app-{'a' * 25}-{'b' * 25}.aionapp.ai"
    suffix = "/agents/sales%20%26%20support/report"
    context = AionRuntimeContext()

    def discovered(stable_host, pin_host):
        return SimpleNamespace(
            deployment_preview_url=f"{preview}/http",
            version_preview_url=f"{preview}/versions/v/http",
            deployment_proxy_url=app,
            version_proxy_url=pinned,
            deployment_direct_url=f"https://{stable_host}",
            version_direct_url=f"https://{pin_host}",
        )

    old_stable, old_pin = "agent-stable.aion.to", "agent-pin.aion.to"
    new_stable, new_pin = f"{prefix}agent-stable.aionapp.ai", f"{prefix}agent-pin.aionapp.ai"
    resolver.side_effect = [
        discovered(old_stable, old_pin),
        discovered(new_stable, old_pin),
        discovered(new_stable, new_pin),
        RuntimeError("Discovery unavailable"),
    ]
    for now, stable, pin in [
        (0, old_stable, old_pin),
        (59, old_stable, old_pin),
        (60, new_stable, old_pin),
        (120, new_stable, new_pin),
    ]:
        urls = await asyncio.gather(
            public_url("report", mode="direct"),
            context.public_url("report", target="version", mode="direct"),
            public_url("report"),
            context.public_url("report", target="version"),
            context.public_url("report", mode="proxy"),
            public_url("report", mode="proxy", target="version"),
        )
        assert urls == [
            f"https://{stable}{suffix}",
            f"https://{pin}{suffix}",
            f"{preview}/http{suffix}",
            f"{preview}/versions/v/http{suffix}",
            app + suffix,
            pinned + suffix,
        ]
    assert resolver.await_count == 3

    now = 180
    with pytest.raises(PublicUrlUnavailableError, match="discovery failed"):
        await public_url("report", mode="direct")


async def test_expiry_identity_change_and_shutdown(resolver, monkeypatch):
    monkeypatch.setattr(server, "monotonic", lambda: 0)
    await public_url("a")
    await public_url("a")
    assert resolver.await_count == 1
    monkeypatch.setattr(server, "monotonic", lambda: 61)
    await public_url("a")
    server.api_settings.client_id = "second"
    await public_url("a")
    assert resolver.await_count == 3
    replacement = server.RuntimePublicUrls("two")
    bind_public_urls(replacement)
    try:
        assert (await public_url("a")).endswith("/agents/two/a")
        server.api_settings.has_credentials = False
        with pytest.raises(PublicUrlUnavailableError, match="credentials"):
            await public_url("a")
    finally:
        unbind_public_urls(replacement)
        await replacement.close()
    with pytest.raises(PublicUrlUnavailableError, match="Start"):
        await public_url("a")


@pytest.mark.parametrize("path", ["", "//example.org/x", "https://example.org/x", "/../x",
                                  "a/%2e./b", "a%2fb", "a%252Fb", "a%5Cb", "a\\b", "a\nx", "a%"])
async def test_invalid_paths_never_trigger_discovery(path, resolver):
    with pytest.raises(ValueError):
        await public_url(path)
    resolver.assert_not_awaited()


def test_core_imports_no_server_or_api():
    subprocess.run([sys.executable, "-c",
                    "import sys; from aion.core.runtime import public_url; "
                    "assert not {'aion.server', 'aion.api', 'aion.proxy'} & set(sys.modules)"], check=True)
