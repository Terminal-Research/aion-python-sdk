"""Stream a video or speech result from an Aion download URL."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing, asynccontextmanager, closing, contextmanager
from typing import TYPE_CHECKING

import httpx

from .callback_errors import model_callback_errors
from .model_service_client import _same_origin, aion_model_request_headers

if TYPE_CHECKING:
    from openai import AsyncOpenAI, OpenAI


def _result_url(url: str, base_url: httpx.URL | None = None) -> str:
    """Keep credentials on the configured service when following a returned link."""
    target = httpx.URL(url)
    if target.scheme not in {"http", "https"} or not target.host or target.userinfo:
        raise ValueError("Expected an absolute Aion result URL")
    if base_url is not None and not _same_origin(target, str(base_url)):
        raise ValueError("The result URL must use the configured Aion origin")
    return str(target)


@contextmanager
def download_model_media(url: str, *, client: OpenAI | None = None) -> Iterator[httpx.Response]:
    """Open a streamed video or speech download and close it on context exit.

    Args:
        url: A download URL supplied by Aion.
        client: Pass the Aion model client for a protected URL. Omit it for
            a signed share URL to download without Aion credentials.

    Yields:
        An HTTP response. Iterate over its ``iter_bytes()`` inside the context.
    """
    if client is None:
        with httpx.stream("GET", _result_url(url)) as response:
            response.raise_for_status()
            yield response
    else:
        with model_callback_errors():
            response = client.get(
                _result_url(url, client.base_url), cast_to=httpx.Response, stream=True,
                options={"headers": aion_model_request_headers(), "follow_redirects": False},
            )
        with closing(response):
            yield response


@asynccontextmanager
async def download_model_media_async(
    url: str, *, client: AsyncOpenAI | None = None,
) -> AsyncIterator[httpx.Response]:
    """Open the protected or signed download asynchronously. Iterate with ``aiter_bytes()``."""
    if client is None:
        async with httpx.AsyncClient() as public:
            async with public.stream("GET", _result_url(url)) as response:
                response.raise_for_status()
                yield response
    else:
        with model_callback_errors():
            response = await client.get(
                _result_url(url, client.base_url), cast_to=httpx.Response, stream=True,
                options={"headers": aion_model_request_headers(), "follow_redirects": False},
            )
        async with aclosing(response):
            yield response
