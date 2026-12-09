"""Configuration file reader and parser for Aion agents.

Handles loading, parsing, and validation of YAML configuration files
using Pydantic models.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Optional

import yaml
from pydantic import ValidationError

from aion.core.utils.path import get_config_path

from .exceptions import ConfigurationError
from .models import AgentCapabilitiesConfig, AgentConfig, AionConfig, McpConfig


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


class AionConfigReader:
    """Handles loading, parsing, and validation of Aion configuration files."""

    def __init__(
        self,
        config_path: Optional[Path] = None,
        logger_: Optional[logging.Logger] = None,
    ):
        self.config_path = config_path or get_config_path()
        self.logger = logger_ or logging.getLogger(__name__)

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

    @staticmethod
    def _known_keys(location: tuple) -> str:
        """The keys accepted beside the unknown one, for the error message.

        An unknown key is almost always a typo or a key from another product's
        config, and either way the useful half of the message is what could
        have stood there instead. The location tells which model was being
        validated: an unknown key directly under `aion` is the top level, one
        two levels down under `agents` is an agent, and one under an agent's
        `capabilities` is a capability.
        """
        if len(location) >= 4 and location[0] == "agents" and location[2] == "capabilities":
            model = AgentCapabilitiesConfig
        elif len(location) >= 3 and location[0] == "agents":
            model = AgentConfig
        elif len(location) >= 2 and location[0] == "mcp":
            model = McpConfig
        else:
            model = AionConfig
        return ", ".join(sorted(model.model_fields))

    def _format_pydantic_error(self, error: ValidationError) -> str:
        error_messages = []

        for err in error.errors():
            location = " -> ".join(str(loc) for loc in err["loc"])
            error_type = err["type"]
            message = err["msg"]

            if error_type == "extra_forbidden":
                readable_msg = (
                    f"Unknown key '{location}' in aion.yaml. "
                    f"Known keys at this level: {self._known_keys(err['loc'])}"
                )
            elif error_type == "missing":
                readable_msg = f"Required field '{location}' is missing"
            elif error_type == "value_error":
                readable_msg = f"Invalid value for '{location}': {message}"
            elif error_type == "type_error":
                readable_msg = f"Wrong type for '{location}': {message}"
            elif error_type == "enum":
                readable_msg = f"Invalid enum value for '{location}': {message}"
            elif "greater_than" in error_type:
                readable_msg = f"Value for '{location}' must be greater than specified minimum: {message}"
            elif "less_than" in error_type:
                readable_msg = f"Value for '{location}' must be less than specified maximum: {message}"
            else:
                readable_msg = f"Validation error for '{location}': {message}"

            error_messages.append(readable_msg)

        return "\n".join(error_messages)

    def validate_and_parse_config(self, config_data: Dict[str, Any]) -> AionConfig:
        try:
            normalized_data = self._normalize_config_structure(config_data)
            self.logger.debug(
                "Validating configuration with keys: %s", list(normalized_data.keys())
            )
            return AionConfig(**normalized_data)

        except ValidationError as e:
            formatted_error = self._format_pydantic_error(e)
            raise ConfigurationError(
                "Configuration validation failed",
                details=formatted_error,
                file_path=self.config_path,
            ) from e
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
            formatted_error = self._format_pydantic_error(e)
            raise ConfigurationError(
                "Agent configuration validation failed", details=formatted_error
            ) from e
