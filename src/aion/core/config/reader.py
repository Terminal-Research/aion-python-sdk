"""Configuration file reader and parser for Aion agents.

Handles loading, parsing, and validation of YAML configuration files
using Pydantic models.

A key this SDK version does not support is dropped with a warning, so an
``aion.yaml`` written for another SDK version still starts the server. A
supported key with a wrong value refuses the whole file.
"""

from __future__ import annotations

import copy
import logging
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import yaml
from pydantic import ValidationError

from aion.core.utils.optional_deps import DISTRIBUTION
from aion.core.utils.path import get_config_path

from .exceptions import ConfigurationError
from .models import AgentConfig, AionConfig


def _position(mark: Any) -> str:
    """A YAML mark as ``line L, column C``, both counted from 1."""
    return f"line {mark.line + 1}, column {mark.column + 1}"


def _describe_yaml_error(error: yaml.YAMLError) -> str:
    """Where and why the YAML parser stopped, without the file's path.

    PyYAML names the file in every position it reports, so its own text
    repeats the path the error already carries; this keeps the positions and
    the problem only, as ``line 4, column 1: expected ',' or '}', but got
    '<stream end>' (while parsing a flow mapping at line 3, column 8)``.
    """
    if not isinstance(error, yaml.MarkedYAMLError) or error.problem is None:
        return str(error)
    text = error.problem
    if error.problem_mark is not None:
        text = f"{_position(error.problem_mark)}: {text}"
    if error.context:
        context = error.context
        if error.context_mark is not None:
            context = f"{context} at {_position(error.context_mark)}"
        text = f"{text} ({context})"
    return text


def sdk_version() -> str:
    """The installed SDK version, for messages about keys it does not support."""
    try:
        return version(DISTRIBUTION)
    except PackageNotFoundError:
        return "0.0.0+dev"


def _key_path(location: tuple, root: str = "aion") -> str:
    """A validation location as the key's path in ``aion.yaml``.

    ``("agents", "seo", "skills", 0, "nmae")`` becomes
    ``aion.agents.seo.skills[0].nmae``.
    """
    path = root
    for part in location:
        path += f"[{part}]" if isinstance(part, int) else f".{part}"
    return path


def _drop_key(data: Any, location: tuple) -> bool:
    """Remove the key at ``location`` from ``data``; False when it is not there."""
    *parents, key = location
    for part in parents:
        try:
            data = data[part]
        except (KeyError, IndexError, TypeError):
            return False
    if not isinstance(data, dict) or key not in data:
        return False
    del data[key]
    return True


INVALID_KEYS_HEADING = "Invalid keys in aion.yaml:"
"""The heading of the list of keys whose values refuse ``aion.yaml``."""


def unsupported_keys_heading() -> str:
    """The heading of the list of keys this SDK version ignores."""
    return f"Unsupported keys in aion.yaml (ignored by {DISTRIBUTION} {sdk_version()}):"


def key_list(heading: str, items: Iterable[str]) -> str:
    """A heading and one ``  - item`` line for each item, as ``aion serve`` and ``aion validate`` print them."""
    return "\n".join([heading, *(f"  - {item}" for item in items)])


def _problems(error: ValidationError, root: str = "aion") -> List[Tuple[str, str]]:
    """``(key, reason)`` for each error, the key as its path in ``aion.yaml``."""
    problems = []
    for err in error.errors():
        if err["type"] == "missing":
            reason = "required"
        elif err["type"] == "extra_forbidden":
            reason = "not supported"
        else:
            reason = err["msg"].removeprefix("Value error, ")
        problems.append((_key_path(err["loc"], root), reason))
    return problems


class InvalidKeysError(ConfigurationError):
    """``aion.yaml`` gives a supported key a value this SDK refuses, or lacks a required one.

    Its text is :data:`INVALID_KEYS_HEADING` and one line per key:
    ``  - aion.agents.echo.version: Version must be in format X.Y.Z``.

    Attributes:
        problems: ``(key, reason)`` for each refused key, in file order.
    """

    def __init__(self, problems: Iterable[Tuple[str, str]], file_path: Optional[Path] = None):
        self.problems = list(problems)
        text = key_list(INVALID_KEYS_HEADING, (f"{key}: {reason}" for key, reason in self.problems))
        super().__init__(INVALID_KEYS_HEADING, details=text, file_path=file_path)
        self.args = (text,)

    def __str__(self) -> str:
        return self.args[0]


class AionConfigReader:
    """Handles loading, parsing, and validation of Aion configuration files.

    Attributes:
        unsupported_keys: The paths of the keys the last validation dropped
            because this SDK version does not support them, such as
            ``aion.mcp``. Filled even when the file is refused for another
            reason.
    """

    def __init__(
        self,
        config_path: Optional[Path] = None,
        logger_: Optional[logging.Logger] = None,
    ):
        self.config_path = config_path or get_config_path()
        self.logger = logger_ or logging.getLogger(__name__)
        self.unsupported_keys: List[str] = []

    def load_config_file(self) -> Dict[str, Any]:
        if not self.config_path.exists():
            raise ConfigurationError(
                "Configuration file not found",
                details=f"File path: {self.config_path}",
                file_path=self.config_path,
            )

        try:
            with self.config_path.open("r", encoding="utf-8") as fh:
                data = yaml.safe_load(fh)

            if data is None:
                raise ConfigurationError(
                    "Configuration file is empty", file_path=self.config_path
                )

            if not isinstance(data, dict):
                raise ConfigurationError(
                    "Configuration file must contain a YAML mapping (dictionary) at the root level",
                    details=f"Found: {type(data).__name__}",
                    file_path=self.config_path,
                )

            return data

        except yaml.YAMLError as e:
            raise ConfigurationError(
                "Invalid YAML syntax in configuration file",
                details=_describe_yaml_error(e),
                file_path=self.config_path,
            ) from e
        except UnicodeDecodeError as e:
            raise ConfigurationError(
                "Configuration file encoding error",
                details=f"Expected UTF-8 encoding. Error: {e}",
                file_path=self.config_path,
            ) from e
        except Exception as e:
            raise ConfigurationError(
                "Failed to read configuration file",
                details=str(e),
                file_path=self.config_path,
            ) from e

    def _normalize_config_structure(
        self, config_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        if "aion" not in config_data:
            raise ConfigurationError(
                "Configuration file must contain an 'aion' section at the root level",
                details="Expected structure: aion:\n  deployment:\n    ...\n  agents:\n    ...",
                file_path=self.config_path,
            )

        self.logger.debug("Found 'aion' key in config, extracting nested configuration")
        aion_data = config_data["aion"]

        if not isinstance(aion_data, dict):
            raise ConfigurationError(
                "The 'aion' section must be a dictionary",
                details=f"Found: {type(aion_data).__name__}",
                file_path=self.config_path,
            )

        return aion_data

    def _validate(self, data: Dict[str, Any]) -> AionConfig:
        """Validate ``data``, leaving out the keys this SDK version does not support.

        The models refuse a key they do not declare. Here every such key is
        recorded in :attr:`unsupported_keys`, removed from ``data`` and named
        in a warning of its own, and ``data`` is validated again without
        them, so only the errors of supported keys refuse the file.

        Raises:
            ValidationError: A supported key has a wrong value, or a required
                one is missing.
        """
        try:
            return AionConfig(**data)
        except ValidationError as error:
            for err in error.errors():
                if err["type"] == "extra_forbidden" and _drop_key(data, err["loc"]):
                    self.unsupported_keys.append(_key_path(err["loc"]))
            if not self.unsupported_keys:
                raise
        self.logger.warning(key_list(unsupported_keys_heading(), self.unsupported_keys))
        return AionConfig(**data)

    def validate_and_parse_config(self, config_data: Dict[str, Any]) -> AionConfig:
        self.unsupported_keys = []
        try:
            normalized_data = copy.deepcopy(self._normalize_config_structure(config_data))
            self.logger.debug(
                "Validating configuration with keys: %s", list(normalized_data.keys())
            )
            return self._validate(normalized_data)

        except ValidationError as e:
            raise InvalidKeysError(_problems(e), file_path=self.config_path) from e
        except Exception as e:
            raise ConfigurationError(
                "Unexpected error during configuration validation",
                details=str(e),
                file_path=self.config_path,
            ) from e

    def load_and_validate_config(self) -> AionConfig:
        self.logger.info("Loading configuration from %s", self.config_path)

        try:
            config_data = self.load_config_file()
            aion_config = self.validate_and_parse_config(config_data)
            self.logger.info(
                "Successfully loaded configuration with %d agents",
                len(aion_config.agents),
            )
            return aion_config

        except ConfigurationError:
            raise
        except Exception as e:
            raise ConfigurationError(
                "Unexpected error while loading configuration",
                details=str(e),
                file_path=self.config_path,
            ) from e

    def validate_agent_config(self, agent_data: Dict[str, Any]) -> AgentConfig:
        try:
            return AgentConfig(**agent_data)
        except ValidationError as e:
            details = "\n".join(f"{key}: {reason}" for key, reason in _problems(e, root="agent"))
            raise ConfigurationError("Agent configuration validation failed", details=details) from e
