"""Reading the SDK's settings from the process environment."""

from typing import TypeVar

from pydantic import ValidationError
from pydantic_settings import BaseSettings

from aion.core.exceptions import ConfigurationError

__all__ = ["load_env_settings"]

SettingsT = TypeVar("SettingsT", bound=BaseSettings)

_VALUE_ERROR_PREFIX = "Value error, "


def load_env_settings(settings_class: type[SettingsT]) -> SettingsT:
    """Read ``settings_class`` from the environment, or say which variable is wrong.

    The SDK reads its settings when their module is imported, so a bad value
    would otherwise surface as Pydantic's ``ValidationError``: a multi-line
    report that names the model rather than the variable. It is raised as a
    :class:`ConfigurationError` instead, with one clause per variable, which
    the ``aion`` CLI prints as its error line. The value itself is never
    repeated: a variable may hold a secret or a database URL.

    Args:
        settings_class: The settings model to read.

    Returns:
        The settings read from the environment.

    Raises:
        ConfigurationError: An environment variable holds a value the model refuses.
    """
    try:
        return settings_class()
    except ValidationError as error:
        problems = "; ".join(
            _describe(item["loc"], item["msg"])
            for item in error.errors(include_url=False, include_input=False)
        )
        # Pydantic's own report repeats the refused value; the clauses above
        # carry everything else it says.
        raise ConfigurationError(problems) from None


def _describe(location: tuple[int | str, ...], message: str) -> str:
    """One clause naming the variable at ``location`` and what is wrong with it."""
    detail = message.removeprefix(_VALUE_ERROR_PREFIX)
    name = ".".join(str(part) for part in location)
    if not name or detail.startswith(name):
        return detail
    return f"{name} is invalid: {detail}"
