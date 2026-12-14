"""How the JSON-RPC binding answers an error the server did not plan for.

An exception that is neither an A2A error nor a JSON-RPC error - a database
that refuses the connection, a bug - carries text written for whoever runs
the server: addresses, credentials' user names, SQL statements and their
parameters. a2a-sdk puts that text into the ``-32603`` answer it builds from
such an exception. Here such an answer becomes a bare ``InternalError``,
``Internal error`` and the standard ErrorInfo detail, and the exception goes
to the server log with its traceback.

An error raised on purpose for the client is left as it is: an A2A error,
and an ``InternalError`` that code raised with a message of its own.
"""

import logging
import sys
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from typing import Any

from a2a.server.jsonrpc_models import JSONRPCError
from a2a.utils.errors import A2AError, InternalError

logger = logging.getLogger(__name__)


def is_unexpected(error: BaseException | None) -> bool:
    """Whether ``error`` is an exception the server did not raise for the client."""
    return isinstance(error, Exception) and not isinstance(error, A2AError | JSONRPCError)


def answered_unexpected_error() -> bool:
    """Whether the exception being handled right now is an unexpected one.

    a2a-sdk builds its ``-32603`` answer, ``InternalError(message=str(e))``,
    inside the ``except`` clause that caught the exception, and passes it on
    to ``_generate_error_response`` from there; the exception being handled
    is the one that answer was built from.
    """
    return is_unexpected(sys.exc_info()[1])


async def unexpected_errors_as_internal(
    stream: AsyncIterator[Any],
    *,
    log_message: str,
    error_event: Callable[[InternalError], Any] | None = None,
) -> AsyncGenerator[Any, None]:
    """``stream``, with an unexpected exception turned into a bare ``InternalError``.

    The exception is logged once, with its traceback. A2A and JSON-RPC
    errors pass through as they are.

    Args:
        stream: The events of a streaming response.
        log_message: The ERROR record's message for an unexpected exception.
        error_event: Renders the ``InternalError`` as the stream's last event.
            Without it the ``InternalError`` is raised, for a consumer that
            renders A2A errors itself.

    Raises:
        InternalError: ``stream`` raised an unexpected exception and no
            ``error_event`` was given.
    """
    try:
        async for item in stream:
            yield item
    except Exception as error:
        if not is_unexpected(error):
            raise
        logger.error(log_message, exc_info=True)
        if error_event is None:
            raise InternalError() from error
        yield error_event(InternalError())
    finally:
        aclose = getattr(stream, 'aclose', None)
        if aclose is not None:
            await aclose()


__all__ = ['answered_unexpected_error', 'is_unexpected', 'unexpected_errors_as_internal']
