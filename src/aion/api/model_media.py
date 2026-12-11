"""Stream a video or speech result from an Aion download URL."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing, asynccontextmanager, closing, contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, NoReturn

import httpx

from .callback_errors import model_callback_errors
from .model_service_client import _same_origin, aion_model_request_headers

if TYPE_CHECKING:
    from openai import AsyncOpenAI, OpenAI


_active_share: ContextVar[httpx.URL | None] = ContextVar("aion_media_share", default=None)
_ERROR_BODY_LIMIT = 64 * 1024
_SIGNED_TIMEOUT = httpx.Timeout(5.0, read=30.0)


def _redact_share(record: logging.LogRecord) -> bool:
    """Redact the active GET even if another log filter already formatted it."""
    target = _active_share.get()
    if target is not None:
        message = record.getMessage()
        if str(target) in message:
            record.msg = message.replace(str(target), "[signed media URL]")
            record.args = ()
    return True


@contextmanager
def _signed_url(url: str) -> Iterator[httpx.URL]:
    target = httpx.URL(_result_url(url))
    logging.getLogger("httpx").addFilter(_redact_share)
    token = _active_share.set(target)
    try:
        yield target
    finally:
        _active_share.reset(token)


def _raise_signed_error(response: httpx.Response, body: bytes) -> NoReturn:
    """Preserve a complete, bounded error envelope after the stream is closed."""
    origin = response.url.copy_with(path="/", query=None, fragment=None)
    error = httpx.Response(
        response.status_code, request=httpx.Request("GET", origin),
        content=body if len(body) <= _ERROR_BODY_LIMIT else b"",
    )
    # HTTPX already decoded the bytes. Attach wire headers after construction.
    error.headers = response.headers.copy()
    error.headers.pop("Location", None)
    raise httpx.HTTPStatusError(
        f"Signed media download returned HTTP {error.status_code}.",
        request=error.request, response=error,
    )


def _result_url(url: str, base_url: httpx.URL | None = None) -> str:
    """Keep credentials on the configured service when following a returned link."""
    target = httpx.URL(url)
    if target.scheme not in {"http", "https"} or not target.host or target.userinfo:
        raise ValueError("Expected an absolute Aion result URL")
    if base_url is not None and not _same_origin(target, str(base_url)):
        raise ValueError("The result URL must use the configured Aion origin")
    return str(target)


@contextmanager
def download_model_media(
    url: str, *, client: OpenAI | None = None, timeout: float | httpx.Timeout | None = None,
) -> Iterator[httpx.Response]:
    """Open a streamed video or speech download and close it on context exit.

    Args:
        url: A download URL supplied by Aion.
        client: Pass the Aion model client for a protected URL. Omit it for
            a signed share URL to download without Aion credentials.
        timeout: Override this GET's timeout in seconds or pass an HTTPX timeout.
            Signed downloads allow 30 seconds between reads by default.
            Protected downloads use the supplied client's timeout by default.

    Yields:
        An HTTP response. Iterate over its ``iter_bytes()`` inside the context.

    Raises:
        httpx.HTTPStatusError: A signed GET failed. Aion's error envelope is
            available in ``exc.response.json()`` when the body is complete and
            within 64 KiB. Protected GETs propagate the client's APIStatusError.
    """
    if client is None:
        with httpx.Client(timeout=_SIGNED_TIMEOUT if timeout is None else timeout) as public:
            with _signed_url(url) as target:
                response = public.send(public.build_request("GET", target), stream=True)
            with closing(response):
                if not response.is_success:
                    try:
                        body = next(response.iter_bytes(_ERROR_BODY_LIMIT + 1), b"")
                    except httpx.RequestError:
                        body = b""
                    _raise_signed_error(response, body)
                yield response
    else:
        with model_callback_errors():
            reader = client.with_options(max_retries=0, timeout=client.timeout if timeout is None else timeout)
            response = reader.get(
                _result_url(url, client.base_url), cast_to=httpx.Response, stream=True,
                options={"headers": aion_model_request_headers(), "follow_redirects": False},
            )
        with closing(response):
            yield response


@asynccontextmanager
async def download_model_media_async(
    url: str, *, client: AsyncOpenAI | None = None, timeout: float | httpx.Timeout | None = None,
) -> AsyncIterator[httpx.Response]:
    """Stream with ``aiter_bytes()`` using the same timeout rules as ``download_model_media``."""
    if client is None:
        async with httpx.AsyncClient(timeout=_SIGNED_TIMEOUT if timeout is None else timeout) as public:
            with _signed_url(url) as target:
                response = await public.send(public.build_request("GET", target), stream=True)
            async with aclosing(response):
                if not response.is_success:
                    try:
                        body = await anext(response.aiter_bytes(_ERROR_BODY_LIMIT + 1), b"")
                    except httpx.RequestError:
                        body = b""
                    _raise_signed_error(response, body)
                yield response
    else:
        with model_callback_errors():
            reader = client.with_options(max_retries=0, timeout=client.timeout if timeout is None else timeout)
            response = await reader.get(
                _result_url(url, client.base_url), cast_to=httpx.Response, stream=True,
                options={"headers": aion_model_request_headers(), "follow_redirects": False},
            )
        async with aclosing(response):
            yield response
