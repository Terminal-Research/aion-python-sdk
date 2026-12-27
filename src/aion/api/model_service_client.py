"""OpenAI-compatible model API configuration helpers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Mapping, NoReturn
from uuid import uuid4
from weakref import WeakValueDictionary

import httpx
from aion.api.control_plane import (
    AION_PRINCIPAL_SELECTOR_HEADER,
    PrincipalSelector,
    PrincipalSelectorKind,
)
from aion.api.exceptions import AionAuthenticationError, AionDaemonIdentityRequired, AionModelPrincipalError
from aion.api.callback_attribution import apply_callback_headers, callback_headers
from aion.api.callback_errors import callback_response_hook, async_callback_response_hook
from aion.api.http.jwt_manager import (
    AionJWTManager,
    AionRefreshingJWTManager,
    aion_jwt_manager,
)
from aion.core.constants import AION_USAGE_ATTRIBUTION_HEADER
from aion.core.runtime.context import get_aion_runtime_context
from aion.core.settings import api_settings

UsageAttributionProvider = Callable[[], str | None]
ModelApiKeyProvider = Callable[[], str]

logger = logging.getLogger(__name__)

_AION_OPENAI_API_KEY_PLACEHOLDER = "aion-runtime-token"

_IDENTITY_DOCS_URL = "https://docs.aion.to/docs/concepts/identities"

ENVIRONMENT_PRINCIPAL_MESSAGE = (
    "This invocation's environment has no Daemon Identity, so the only "
    "principal available is the environment itself ({selector}). The model "
    "service accepts a user or an agent identity and never an agent "
    "environment, so the request would be attributed to the agent version and "
    "refused. Assign a Daemon Identity to this environment in the control "
    f"plane. See {_IDENTITY_DOCS_URL}."
)

INVALID_PRINCIPAL_MESSAGE = (
    "Principal selector {selector!r} is not a valid Aion selector, so this "
    "model call cannot be attributed: {reason}"
)


class _ModelCallbackFailure(httpx.Response):
    """Deliver a callback error at OpenAI's status check, outside its transport retry loop."""

    def __init__(self, request: httpx.Request, error: AionAuthenticationError | AionDaemonIdentityRequired) -> None:
        response = getattr(error, "response", None)
        if isinstance(response, httpx.Response):
            # HTTPX has already decoded the body in the response hook. Attach
            # its wire headers after buffering so HTTPX does not decode it twice.
            super().__init__(response.status_code, request=response.request, content=response.content,
                             extensions=response.extensions)
            self.headers = response.headers.copy()
        else:
            # Attribution validation rejected the prepared request locally.
            # The caller receives its original exception, with no HTTP status.
            super().__init__(400, request=request)
        self._callback_error = error

    def raise_for_status(self) -> NoReturn:
        raise self._callback_error


class ModelHttpClient(httpx.Client):
    """HTTPX client for OpenAI that preserves errors from Aion's callback hooks."""

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        try:
            return super().send(request, **kwargs)
        except (AionAuthenticationError, AionDaemonIdentityRequired) as error:
            return _ModelCallbackFailure(request, error)


class AsyncModelHttpClient(httpx.AsyncClient):
    """Async HTTPX client for OpenAI that preserves errors from Aion's callback hooks."""

    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        try:
            return await super().send(request, **kwargs)
        except (AionAuthenticationError, AionDaemonIdentityRequired) as error:
            return _ModelCallbackFailure(request, error)


@dataclass(frozen=True)
class AionModelClientConfig:
    """Configuration for OpenAI-compatible model clients."""

    base_url: str
    api_key: str | ModelApiKeyProvider
    default_headers: Mapping[str, str] = field(default_factory=dict)

    async_api_key: str | Callable[[], Awaitable[str]] | None = None

    @property
    def _default_usage(self) -> str | None:
        return httpx.Headers(self.default_headers).get(AION_USAGE_ATTRIBUTION_HEADER)

    def _client_kwargs(self) -> dict[str, object]:
        """Model URL, credentials and caller-supplied headers."""
        kwargs: dict[str, object] = {
            "base_url": self.base_url,
            "api_key": self.api_key,
        }
        headers = dict(self.default_headers)
        if headers:
            kwargs["default_headers"] = headers
        return kwargs

    async def _async_key(self) -> str:
        if self.async_api_key is not None:
            return await self.async_api_key() if callable(self.async_api_key) else self.async_api_key
        if callable(self.api_key):
            return await asyncio.to_thread(self.api_key)
        return self.api_key

    def openai_kwargs(self, *, http_client: httpx.Client | None = None) -> dict[str, object]:
        """Configure OpenAI with send-time attribution and callback error handling.

        Args:
            http_client: Optional replacement with its own attribution and
                response hooks. For callable keys the SDK installs one
                hook per client. Closing the OpenAI client also closes the
                supplied HTTP client.
        """
        kwargs = self._client_kwargs()
        client = http_client if http_client is not None else _aion_model_http_client(
            None, self.base_url, ModelHttpClient, self._default_usage
        )
        if callable(self.api_key):
            # OpenAI stores a callable's result on the shared sync client
            # before building headers. Another thread can overwrite that key
            # in between. Resolve the bearer on the sending thread's request.
            if http_client is None:
                key = _RequestKey(self.base_url, self.api_key, _AION_OPENAI_API_KEY_PLACEHOLDER)
                client.event_hooks["request"].insert(0, key.authorize)
                kwargs["api_key"] = key.placeholder
            else:
                kwargs["api_key"] = _SharedClientKeys.register(client, self.base_url, self.api_key)
        kwargs["http_client"] = client
        return kwargs

    def async_openai_kwargs(self, *, http_client: httpx.AsyncClient | None = None) -> dict[str, object]:
        """Configure AsyncOpenAI with an awaitable bearer provider and async hooks.

        Args:
            http_client: Optional replacement with its own event hooks and the
                same lifetime as the OpenAI client.
        """
        kwargs = self._client_kwargs()
        kwargs["api_key"] = self._async_key
        kwargs["http_client"] = http_client if http_client is not None else _aion_model_async_http_client(
            None, self.base_url, AsyncModelHttpClient, self._default_usage
        )
        return kwargs

    def litellm_kwargs(self) -> dict[str, object]:
        """Return keyword arguments accepted by LiteLLM model wrappers."""
        kwargs: dict[str, object] = {
            "api_base": self.base_url,
            "api_key": self.api_key,
        }
        headers = dict(self.default_headers)
        headers.setdefault("Accept", "application/json, text/event-stream")
        kwargs["extra_headers"] = headers
        return kwargs

    def langchain_openai_kwargs(self) -> dict[str, object]:
        """Configure LangChain with request-scoped credentials and typed Aion callback errors."""
        # Aion owns authentication for managed models. Refresh even if a
        # graph forwards stale extra headers from a previous invocation.
        # Raw OpenAI clients allow explicit key overrides, so their hook
        # only replaces the placeholder issued to that client.
        kwargs = self._client_kwargs()
        provider = self.api_key if callable(self.api_key) else None
        if provider is not None:
            kwargs["api_key"] = _AION_OPENAI_API_KEY_PLACEHOLDER
        kwargs["http_client"] = _aion_model_http_client(
            provider, self.base_url, ModelHttpClient, self._default_usage,
        )
        kwargs["http_async_client"] = _aion_model_async_http_client(
            self._async_key if provider is not None or self.async_api_key else None,
            self.base_url, AsyncModelHttpClient,
            self._default_usage,
        )
        kwargs["max_retries"] = 0
        return kwargs


def aion_model_base_url() -> str:
    """Return the Aion OpenAI-compatible model API base URL.

    The model service is served by the same host as the rest of the platform
    API, under ``/v1``: ``{AION_API_HOST}/v1``.
    """
    base_url = api_settings.http_url.rstrip("/")
    return f"{base_url}/v1"


def aion_model_api_key(
        jwt_manager: AionRefreshingJWTManager | None = None,
) -> str:
    """Return a current Aion JWT for OpenAI-compatible model clients."""
    manager = jwt_manager or aion_jwt_manager
    token = manager.get_token_sync()
    if not token:
        raise AionAuthenticationError("Unable to obtain an Aion API token.")
    return token


def aion_model_api_key_provider(
        jwt_manager: AionRefreshingJWTManager | None = None,
) -> ModelApiKeyProvider:
    """Return a per-request API-key provider backed by the JWT manager."""
    return lambda: aion_model_api_key(jwt_manager)


async def aion_jwt_api_key(
        jwt_manager: AionJWTManager | None = None,
) -> str:
    """Return a short-lived JWT for OpenAI-compatible clients."""
    manager = jwt_manager or aion_jwt_manager
    token = await manager.get_token()
    if not token:
        raise AionAuthenticationError("Unable to obtain an Aion API token.")
    return token


def aion_usage_attribution() -> str | None:
    """Return the current opaque usage-attribution carrier, if available.

    Returns:
        The request-local token supplied by an Aion-managed runtime dispatch,
        or ``None`` outside an attributed runtime request.
    """
    context = get_aion_runtime_context()
    if context is None:
        return None
    return context.get_usage_attribution()


def aion_model_request_headers(
        existing: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
        *,
        usage_attribution_provider: UsageAttributionProvider | None = None,
) -> dict[str, str]:
    """Build model headers with request attribution and the current W3C trace.

    Args:
        existing: Existing transport headers; conflicting inputs are refused.
        usage_attribution_provider: Optional opaque carrier source, which must
            agree with the active request rather than overriding its identity.

    Returns:
        Version callback headers. An explicit traceparent takes precedence.
    """
    return callback_headers(
        existing,
        usage_attribution=usage_attribution_provider() if usage_attribution_provider else None,
        include_trace=True,
    )


def aion_model_principal_selector_value(
        selector: str,
        *,
        strict: bool = False,
) -> str | None:
    """Return a model-service-safe principal selector value.

    Model invocation may run as the authenticated user or as an agent identity.
    The Python SDK does not send agent-environment selectors to the model
    service, which does not accept them.

    Args:
        selector: Candidate Aion principal selector URI.
        strict: Raise instead of returning ``None`` when the selector cannot be
            sent. Callers building a request that is about to go out use this;
            callers merely normalizing a value do not.

    Returns:
        A canonical selector URI when it is valid for model-service requests,
        otherwise ``None``.

    Raises:
        AionModelPrincipalError: When ``strict`` and the selector is invalid or
            names an agent environment.
    """
    try:
        principal = PrincipalSelector.from_header_value(selector)
    except ValueError as exc:
        if strict:
            raise AionModelPrincipalError(
                INVALID_PRINCIPAL_MESSAGE.format(selector=selector, reason=exc),
                selector=selector,
            ) from exc
        logger.error(
            "Aion model service principal selector %r is invalid and will not "
            "be sent: %s",
            selector,
            exc,
        )
        return None

    if principal.kind == PrincipalSelectorKind.AGENT_ENVIRONMENT:
        if strict:
            raise AionModelPrincipalError(
                ENVIRONMENT_PRINCIPAL_MESSAGE.format(selector=selector),
                selector=selector,
            )
        logger.error(
            "Aion model service resolved agent environment principal selector "
            "%r. Model-service requests require user credentials or an agent "
            "identity selector; the environment selector will not be sent.",
            selector,
        )
        return None

    return principal.to_header_value()


def _same_origin(url: httpx.URL, base_url: str) -> bool:
    base = httpx.URL(base_url)
    return (url.scheme, url.host, url.port) == (base.scheme, base.host, base.port)


def aion_model_request_hook(request: httpx.Request, *, base_url: str | None = None) -> None:
    """Scope usage attribution and trace context to the configured Aion origin.

    Args:
        request: Prepared HTTPX request, including redirects.
        base_url: Explicit model service URL for a custom configuration.
    """
    _prepare_request(request, base_url or aion_model_base_url(), None)


def _prepare_request(request: httpx.Request, base_url: str, default_usage: str | None) -> None:
    apply_callback_headers(
        request.headers, same_origin=_same_origin(request.url, base_url), default_usage=default_usage,
    )


async def aion_model_async_request_hook(request: httpx.Request, *, base_url: str | None = None) -> None:
    """Apply the request-local carrier to an asynchronous Aion request."""
    aion_model_request_hook(request, base_url=base_url)


def aion_openai_config() -> AionModelClientConfig:
    """Build config for OpenAI-compatible model clients."""
    return AionModelClientConfig(
        base_url=aion_model_base_url(),
        api_key=aion_model_api_key_provider(),
        async_api_key=aion_jwt_api_key,
    )


@dataclass(frozen=True, repr=False)
class _RequestKey:
    """Keep the same placeholder across threads. Only the HTTP request gets the actual bearer."""

    base_url: str
    provider: ModelApiKeyProvider
    placeholder: str

    def __call__(self) -> str:
        return self.placeholder

    def authorize(self, request: httpx.Request) -> None:
        # A per-request header or with_options(api_key=...) takes precedence.
        if request.headers.get("Authorization") != f"Bearer {self.placeholder}":
            return
        if _same_origin(request.url, self.base_url):
            request.headers["Authorization"] = f"Bearer {self.provider()}"
        else:
            del request.headers["Authorization"]


class _SharedClientKeys:
    """Dispatch a caller-owned HTTP client's requests to their own credential providers."""

    _registration = Lock()

    def __init__(self):
        # The OpenAI client owns its callable key. A long-lived HTTP pool
        # must not keep discarded providers or their captured turns alive.
        self.keys: WeakValueDictionary[str, _RequestKey] = WeakValueDictionary()

    @classmethod
    def register(cls, client: httpx.Client, base_url: str, provider: ModelApiKeyProvider) -> _RequestKey:
        key = _RequestKey(base_url, provider, f"{_AION_OPENAI_API_KEY_PLACEHOLDER}-{uuid4().hex}")
        # Serialize registration only. HTTPX may already be iterating the
        # hooks on another thread. Inserting into that list can run a caller's
        # hook twice, so install one hook on a new list and reuse it.
        with cls._registration:
            hooks = client.event_hooks["request"]
            shared = next((hook for hook in hooks if isinstance(hook, cls)), None)
            if shared is None:
                shared = cls()
                client.event_hooks["request"] = [shared, *hooks]
            shared.keys[f"Bearer {key.placeholder}"] = key
        return key

    def __call__(self, request: httpx.Request) -> None:
        key = self.keys.get(request.headers.get("Authorization"))
        if key is not None:
            key.authorize(request)


def _aion_model_http_client(
    api_key_provider: ModelApiKeyProvider | None, base_url: str, client_type: type[httpx.Client] = httpx.Client,
    default_usage: str | None = None,
) -> httpx.Client:
    return client_type(
        limits=httpx.Limits(max_connections=1000, max_keepalive_connections=100),
        follow_redirects=True,
        event_hooks={"request": [_model_request_hook(api_key_provider, base_url, default_usage)],
                     "response": [callback_response_hook]},
    )


def _aion_model_async_http_client(
    api_key_provider: Callable[[], Awaitable[str]] | None, base_url: str,
    client_type: type[httpx.AsyncClient] = httpx.AsyncClient,
    default_usage: str | None = None,
) -> httpx.AsyncClient:
    return client_type(
        limits=httpx.Limits(max_connections=1000, max_keepalive_connections=100),
        follow_redirects=True,
        event_hooks={"request": [_async_model_request_hook(api_key_provider, base_url, default_usage)],
                     "response": [async_callback_response_hook]},
    )


def _model_request_hook(api_key_provider: ModelApiKeyProvider | None, base_url: str, default_usage: str | None = None):
    def hook(request: httpx.Request) -> None:
        if api_key_provider is not None and _same_origin(request.url, base_url):
            request.headers["Authorization"] = f"Bearer {api_key_provider()}"
        _prepare_request(request, base_url, default_usage)

    return hook


def _async_model_request_hook(api_key_provider: Callable[[], Awaitable[str]] | None, base_url: str, default_usage: str | None = None):
    async def hook(request: httpx.Request) -> None:
        if api_key_provider is not None and _same_origin(request.url, base_url):
            request.headers["Authorization"] = f"Bearer {await api_key_provider()}"
        _prepare_request(request, base_url, default_usage)

    return hook


__all__ = [
    "AION_PRINCIPAL_SELECTOR_HEADER",
    "AION_USAGE_ATTRIBUTION_HEADER",
    "AionModelClientConfig",
    "ModelHttpClient",
    "AsyncModelHttpClient",
    "ModelApiKeyProvider",
    "UsageAttributionProvider",
    "aion_jwt_api_key",
    "aion_model_api_key",
    "aion_model_api_key_provider",
    "aion_model_principal_selector_value",
    "aion_model_request_hook",
    "aion_model_async_request_hook",
    "aion_model_request_headers",
    "aion_model_base_url",
    "aion_openai_config",
    "aion_usage_attribution",
]
