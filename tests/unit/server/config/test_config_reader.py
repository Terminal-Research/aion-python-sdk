"""Tests for AionConfigReader.

Uses temp files so tests are hermetic and need no real filesystem state.
"""

import textwrap
from pathlib import Path

import pytest

from aion.core.config.exceptions import ConfigurationError
from aion.core.config.models import AionConfig
from aion.core.config.reader import AionConfigReader, InvalidKeysError, sdk_version


def _reader(tmp_path: Path, content: str) -> AionConfigReader:
    cfg = tmp_path / "aion.yaml"
    cfg.write_text(textwrap.dedent(content), encoding="utf-8")
    return AionConfigReader(config_path=cfg)


VALID_YAML = """\
    aion:
      agents:
        my_agent:
          path: my.module:Agent
          version: "1.0.0"
"""


class TestLoadConfigFile:
    def test_missing_file_raises(self, tmp_path):
        """load_config_file raises ConfigurationError with 'not found' for a missing file."""
        reader = AionConfigReader(config_path=tmp_path / "nonexistent.yaml")
        with pytest.raises(ConfigurationError, match="not found"):
            reader.load_config_file()

    def test_empty_file_raises(self, tmp_path):
        """load_config_file raises ConfigurationError with 'empty' for an empty YAML file."""
        reader = _reader(tmp_path, "")
        with pytest.raises(ConfigurationError, match="empty"):
            reader.load_config_file()

    def test_non_dict_root_raises(self, tmp_path):
        """load_config_file raises ConfigurationError with 'mapping' for a YAML list at root."""
        reader = _reader(tmp_path, "- item1\n- item2\n")
        with pytest.raises(ConfigurationError, match="mapping"):
            reader.load_config_file()

    def test_invalid_yaml_raises(self, tmp_path):
        """load_config_file raises ConfigurationError with 'YAML' for malformed YAML."""
        reader = _reader(tmp_path, "key: [unclosed bracket\n")
        with pytest.raises(ConfigurationError, match="YAML"):
            reader.load_config_file()

    def test_invalid_yaml_names_the_position_without_the_path(self, tmp_path):
        """The details say where and why parsing stopped; the path is the error's file_path, not repeated."""
        reader = _reader(tmp_path, "aion:\n  agents:\n    a: {path: x\n")
        with pytest.raises(ConfigurationError) as caught:
            reader.load_config_file()
        assert caught.value.details == (
            "line 4, column 1: expected ',' or '}', but got '<stream end>' "
            "(while parsing a flow mapping at line 3, column 8)"
        )
        assert caught.value.file_path == reader.config_path

    def test_valid_yaml_returns_dict(self, tmp_path):
        """load_config_file returns a dict with an 'aion' key for valid YAML."""
        reader = _reader(tmp_path, VALID_YAML)
        data = reader.load_config_file()
        assert isinstance(data, dict)
        assert "aion" in data


class TestValidateAndParseConfig:
    def test_missing_aion_key_raises(self, tmp_path):
        """validate_and_parse_config raises ConfigurationError with \"'aion' section\" when 'aion' key is absent."""
        reader = _reader(tmp_path, VALID_YAML)
        with pytest.raises(ConfigurationError, match="'aion' section"):
            reader.validate_and_parse_config({"no_aion": {}})

    def test_aion_key_not_dict_raises(self, tmp_path):
        """validate_and_parse_config raises ConfigurationError when 'aion' value is not a dict."""
        reader = _reader(tmp_path, VALID_YAML)
        with pytest.raises(ConfigurationError):
            reader.validate_and_parse_config({"aion": "scalar"})

    def test_valid_config_returns_aion_config(self, tmp_path):
        """validate_and_parse_config returns an AionConfig with the expected agents for valid input."""
        reader = _reader(tmp_path, VALID_YAML)
        raw = reader.load_config_file()
        config = reader.validate_and_parse_config(raw)
        assert isinstance(config, AionConfig)
        assert "my_agent" in config.agents

    def test_invalid_agent_version_raises_config_error(self, tmp_path):
        """validate_and_parse_config raises ConfigurationError naming the invalid key for an invalid agent version."""
        reader = _reader(tmp_path, VALID_YAML)
        with pytest.raises(ConfigurationError, match="Invalid keys in aion.yaml"):
            reader.validate_and_parse_config({
                "aion": {
                    "agents": {
                        "bad": {"path": "x:Y", "version": "bad-version"}
                    }
                }
            })


    @pytest.mark.parametrize(
        ("agent", "key"),
        [
            ({"path": "x:Y", "capabilties": {"streaming": False}}, "aion.agents.bad.capabilties"),
            ({"path": "x:Y", "capabilities": {"stream": False}}, "aion.agents.bad.capabilities.stream"),
        ],
    )
    def test_an_unsupported_key_is_ignored_with_a_warning(self, tmp_path, caplog, agent, key):
        """A key this SDK version does not support is dropped, named in a warning, and the file loads."""
        reader = _reader(tmp_path, VALID_YAML)
        with caplog.at_level("WARNING", logger="aion.core.config.reader"):
            config = reader.validate_and_parse_config({"aion": {"agents": {"bad": agent}, "mcp": {"port": 9000}}})
        assert config.agents["bad"].path == "x:Y"
        assert reader.unsupported_keys == [key, "aion.mcp"]
        (record,) = caplog.records
        assert record.levelname == "WARNING"
        assert record.getMessage() == "\n".join([
            f"Unsupported keys in aion.yaml (ignored by aionto-sdk {sdk_version()}):",
            f"  - {key}",
            "  - aion.mcp",
        ])

    def test_the_raw_data_keeps_its_unsupported_keys(self, tmp_path):
        """Dropping a key changes a copy, not the mapping the caller passed."""
        reader = _reader(tmp_path, VALID_YAML)
        raw = {"aion": {"agents": {"a": {"path": "x:Y"}}, "mcp": {"port": 9000}}}
        reader.validate_and_parse_config(raw)
        assert raw["aion"]["mcp"] == {"port": 9000}

    def test_a_wrong_value_refuses_the_file_and_the_unsupported_keys_are_still_named(self, tmp_path):
        """A supported key with a wrong value fails; an unsupported one beside it is not an error."""
        reader = _reader(tmp_path, VALID_YAML)
        with pytest.raises(InvalidKeysError) as refused:
            reader.validate_and_parse_config({
                "aion": {"agents": {"bad": {"version": "one", "skills": [{"id": "s", "name": 5}]}}, "mcp": {"port": 9000}}
            })
        assert str(refused.value) == "\n".join([
            "Invalid keys in aion.yaml:",
            "  - aion.agents.bad.path: required",
            "  - aion.agents.bad.version: Version must be in format X.Y.Z",
            "  - aion.agents.bad.skills[0].name: Input should be a valid string",
        ])
        assert reader.unsupported_keys == ["aion.mcp"]

    def test_a_valid_file_has_no_unsupported_keys(self, tmp_path):
        """Nothing is reported for a file that only uses supported keys."""
        reader = _reader(tmp_path, VALID_YAML)
        reader.load_and_validate_config()
        assert reader.unsupported_keys == []


class TestLoadAndValidateConfig:
    def test_full_pipeline_returns_aion_config(self, tmp_path):
        """load_and_validate_config runs the full pipeline and returns an AionConfig with agents."""
        reader = _reader(tmp_path, VALID_YAML)
        config = reader.load_and_validate_config()
        assert isinstance(config, AionConfig)
        assert len(config.agents) == 1

    def test_missing_file_raises_config_error(self, tmp_path):
        """load_and_validate_config raises ConfigurationError for a missing YAML file."""
        reader = AionConfigReader(config_path=tmp_path / "missing.yaml")
        with pytest.raises(ConfigurationError):
            reader.load_and_validate_config()

    def test_numeric_fields_list_numbers_in_enum(self, tmp_path):
        """An integer or float field of aion.yaml lists the numbers a deployer may choose."""
        reader = _reader(tmp_path, """\
            aion:
              agents:
                my_agent:
                  path: my.module:Agent
                  configuration:
                    max_retries:
                      type: "integer"
                      enum: [1, 3, 5]
                    temperature:
                      type: "float"
                      enum: [0.2, 0.7, 1]
        """)
        configuration = reader.load_and_validate_config().agents["my_agent"].configuration
        assert configuration["max_retries"].enum == [1, 3, 5]
        assert configuration["temperature"].enum == [0.2, 0.7, 1.0]

    def test_an_enum_value_of_another_type_is_refused(self, tmp_path):
        """aion.yaml is refused when an enum lists a value that is not of the field's type."""
        reader = _reader(tmp_path, """\
            aion:
              agents:
                my_agent:
                  path: my.module:Agent
                  configuration:
                    max_retries:
                      type: "integer"
                      enum: ["few", "many"]
        """)
        with pytest.raises(ConfigurationError, match="must be integers for a field of type 'integer', got 'few'"):
            reader.load_and_validate_config()


class TestValidateAgentConfig:
    def test_valid_data_returns_agent_config(self, tmp_path):
        """validate_agent_config returns an AgentConfig with the correct path for valid input."""
        reader = _reader(tmp_path, VALID_YAML)
        agent = reader.validate_agent_config({"path": "mod:Class"})
        assert agent.path == "mod:Class"

    def test_invalid_version_raises_config_error(self, tmp_path):
        """validate_agent_config raises ConfigurationError with 'validation failed' for an invalid version."""
        reader = _reader(tmp_path, VALID_YAML)
        with pytest.raises(ConfigurationError, match="validation failed"):
            reader.validate_agent_config({"path": "mod:Class", "version": "bad"})

    def test_missing_required_path_raises_config_error(self, tmp_path):
        """validate_agent_config raises ConfigurationError when path is missing from the input dict."""
        reader = _reader(tmp_path, VALID_YAML)
        with pytest.raises(ConfigurationError):
            reader.validate_agent_config({})
