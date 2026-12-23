"""Public links for the current agent, with no HTTP or server dependencies."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Literal
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from aion.core.agent_path import build_agent_path
from aion.core.exceptions import PublicUrlUnavailableError

Target = Literal["deployment", "version"]
Mode = Literal["preview", "proxy", "direct"]
Resolver = Callable[[Target, Mode], Awaitable[tuple[str, str]]]

# The SDK runs each agent in its own process. Lifespan and requests run
# in separate tasks, so a lifespan ContextVar cannot carry this binding.
_resolver: Resolver | None = None


def bind_public_urls(resolver: Resolver) -> None:
    """Install the resolver for this process at agent startup."""
    global _resolver
    _resolver = resolver


def unbind_public_urls(resolver: Resolver) -> None:
    """Release the stopped agent without clearing a replacement binding."""
    global _resolver
    if _resolver is resolver:
        _resolver = None


def _validate_path(path: str) -> tuple[str, str, str]:
    if not isinstance(path, str) or not path or path.startswith(("//", " ")):
        raise ValueError("Expected a path relative to this agent")
    if any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise ValueError("Control characters are not valid in a link")
    parts = urlsplit(path)
    raw = parts.path.removeprefix("/")
    decoded = unquote(raw, errors="strict")
    if (parts.netloc or parts.scheme or not raw or "//" in raw or "\\" in decoded
            or any(p in {".", ".."} for p in decoded.split("/"))
            or re.search(r"%(?![0-9a-fA-F]{2})|%(?:2[fF]|25[0-9a-fA-F]{2})", raw)
            or any(ord(c) < 32 or ord(c) == 127 for c in decoded)):
        raise ValueError("Use an application path without an origin or traversal")
    return (quote(raw, safe="/%:@!$&'()*+,;=-._~"),
            quote(parts.query, safe="/?:@!$&'()*+,;=-._~%"),
            quote(parts.fragment, safe="/?:@!$&'()*+,;=-._~%"))


async def public_url(path: str, *, target: Target = "deployment", mode: Mode = "preview") -> str:
    """Build a public link to a route served by the running agent.

    Args:
        path: Application path, optionally including a query and fragment.
        target: "deployment" follows Stable. "version" pins this runtime.
        mode: "preview" opens the Aion file viewer. "proxy" serves a hosted
            app on its own origin. Both require Aion sign-in. "direct"
            bypasses Aion sign-in and forwarding.

    Returns:
        An absolute URL including this agent's mount. The URL grants no access.

    Raises:
        PublicUrlUnavailableError: The server is unbound, discovery fails or
            the selected address is unavailable.
        ValueError: The path, target or mode is invalid.
    """
    if target not in ("deployment", "version"):
        raise ValueError("Expected target 'deployment' or 'version'")
    if mode not in ("preview", "proxy", "direct"):
        raise ValueError("Expected mode 'preview', 'proxy' or 'direct'")
    relative, query, fragment = _validate_path(path)
    if _resolver is None:
        raise PublicUrlUnavailableError(f"Start an Aion agent server to build a {target} {mode} link.")
    base, agent = await _resolver(target, mode)
    parts = urlsplit(base)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment or not agent or agent in (".", "..") or "/" in agent or "\\" in agent):
        raise PublicUrlUnavailableError(f"Invalid {target} {mode} address.")
    mounted = parts.path.rstrip("/") + build_agent_path(agent, relative)
    return urlunsplit((parts.scheme, parts.netloc, mounted, query, fragment))
