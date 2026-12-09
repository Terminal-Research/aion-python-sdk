"""Telling a missing optional dependency from a broken installation.

One distribution ships every ``aion.*`` subpackage; extras only add third-party
libraries. So a ``ModuleNotFoundError`` raised while importing part of the SDK
means one of two very different things, and the caller has to say which:

* the missing module is one of ours - the wheel is incomplete, or something
  shadows the ``aion`` namespace. Nothing the user can install fixes it, and
  swallowing it hides a packaging defect.
* the missing module is a third-party one - an extra is not installed. That is
  ordinary, and the fix is an install command, which
  :func:`missing_extra_error` and :func:`missing_server_extra_error`
  write out.

The exception itself is defined in :mod:`aion.core.exceptions`, with the rest
of the SDK's public hierarchy; it is re-exported here because this is where
the rules for raising it are written down.
"""

from __future__ import annotations

from aion.core.utils.hints import format_hint

from aion.core.exceptions import MissingOptionalDependency

__all__ = [
    "DISTRIBUTION",
    "SERVER_EXTRAS",
    "MissingOptionalDependency",
    "is_own_module",
    "missing_extra_error",
    "missing_server_extra_error",
    "server_extras_hint",
]

# The name on PyPI, not the import namespace: it is what goes after `pip
# install`, and the two do not match.
DISTRIBUTION = "aionto-sdk"


def is_own_module(name: str | None) -> bool:
    """Is ``name`` a module that this distribution ships?

    Other distributions may share the ``aion`` namespace - a toolkit
    package publishes ``aion.toolkits.*`` - and this answers yes for those
    too. Callers that can encounter one check for it by name before asking:
    the evolution wrapper tells a missing toolkit by the module's name
    (``aion.server.agent.execution.extensions.evolution``).
    """
    return bool(name) and (name == "aion" or name.startswith("aion."))


def missing_extra_error(
    feature: str,
    extra: str,
    cause: BaseException | None = None,
) -> MissingOptionalDependency:
    """Build the error for ``feature`` needing the ``extra`` install extra.

    Returned rather than raised, so the caller can attach the original import
    failure with ``raise missing_extra_error(...) from exc``.
    """
    return MissingOptionalDependency(
        format_hint(
            f"{feature} requires optional dependencies. Install them with",
            f'pip install "{DISTRIBUTION}[{extra}]"',
        ),
        name=getattr(cause, "name", None),
    )


# The extras that bring the server stack, each paired with the framework it
# adds on top. Both are named whenever the server layer is missing: the
# failure happens far from the agent's code and cannot tell which framework
# that agent is written against, so the reader picks.
#
# [server] is deliberately absent. It exists in pyproject.toml, and the
# packaging checks install it, but it buys a server with no framework behind
# it - never what someone reading one of these messages wants next.
_SERVER_EXTRA_FRAMEWORKS = (
    ("langgraph-server", "LangGraph agents"),
    ("adk-server", "Google ADK agents"),
)

SERVER_EXTRAS = tuple(extra for extra, _ in _SERVER_EXTRA_FRAMEWORKS)


def server_extras_hint() -> str:
    """The install lines for the agent server extras, one per framework.

    Its own function because two kinds of failure need it: an import that
    found the server libraries missing, and a setting that cannot be used
    without them.
    """
    commands = [
        (f'pip install "{DISTRIBUTION}[{extra}]"', framework)
        for extra, framework in _SERVER_EXTRA_FRAMEWORKS
    ]
    width = max(len(command) for command, _ in commands)
    return format_hint(
        "Install one of the agent server extras",
        *(f"{command.ljust(width)}  # {framework}" for command, framework in commands),
    )


def missing_server_extra_error(
    feature: str,
    cause: BaseException | None = None,
) -> MissingOptionalDependency:
    """Build the error for ``feature`` needing the server layer.

    The counterpart of :func:`missing_extra_error` for everything below the
    authoring toolkits, where no single extra is the answer.
    """
    return MissingOptionalDependency(
        f"{feature} requires optional dependencies.\n{server_extras_hint()}",
        name=getattr(cause, "name", None),
    )
