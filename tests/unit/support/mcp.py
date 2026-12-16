"""What the installed MCP libraries take, for tests that hand them an SDK config."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

from packaging.version import Version

HTTP_ACCEPTED_SINCE = Version("0.2.0")
"""The first ``langchain-mcp-adapters`` release whose server config takes ``"http"``."""


def streamable_http_transport() -> str:
    """Return the name of streamable HTTP in a server config for the installed adapter.

    ``"streamable_http"`` for ``langchain-mcp-adapters`` before 0.2.0, which
    rejects any other name, and ``"http"`` for a later release or when the
    package is not installed.
    """
    try:
        installed = Version(version("langchain-mcp-adapters"))
    except PackageNotFoundError:
        return "http"
    return "http" if installed >= HTTP_ACCEPTED_SINCE else "streamable_http"
