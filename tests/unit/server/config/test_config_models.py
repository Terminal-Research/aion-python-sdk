"""Tests for config/models.py — AgentConfig and AionConfig validators."""

import pytest
from pydantic import ValidationError

from aion.core.config.models import AgentConfig, AgentSkill, AionConfig, ConfigurationField, ConfigurationType


class TestAgentConfigVersion:
    def test_valid_version(self):
        """AgentConfig accepts a valid semantic version string."""
        agent = AgentConfig(path="my.module:Agent", version="2.3.4")
        assert agent.version == "2.3.4"

    def test_invalid_version_raises(self):
        """AgentConfig raises ValidationError for a version string not matching X.Y.Z."""
        with pytest.raises(ValidationError, match="X.Y.Z"):
            AgentConfig(path="my.module:Agent", version="1.0")

    def test_version_with_letters_raises(self):
        """AgentConfig raises ValidationError for a version string with a leading letter."""
        with pytest.raises(ValidationError):
            AgentConfig(path="my.module:Agent", version="v1.0.0")


class TestAgentConfigModes:
    def test_default_modes_are_plain_text(self):
        agent = AgentConfig(path="my.module:Agent")
        assert agent.input_modes == ["text/plain"]
        assert agent.output_modes == ["text/plain"]

    def test_a_short_name_is_read_as_its_media_type(self):
        agent = AgentConfig(path="my.module:Agent", input_modes=["text", "json", "image", "audio", "video"])
        assert agent.input_modes == ["text/plain", "application/json", "image/*", "audio/*", "video/*"]

    def test_a_media_type_is_kept_lowercased(self):
        agent = AgentConfig(path="my.module:Agent", input_modes=["image/PNG", "application/pdf", "text/*"])
        assert agent.input_modes == ["image/png", "application/pdf", "text/*"]

    def test_a_mode_named_twice_is_listed_once(self):
        agent = AgentConfig(path="my.module:Agent", output_modes=["text", "text/plain", "json"])
        assert agent.output_modes == ["text/plain", "application/json"]

    @pytest.mark.parametrize("mode", ["pdf", "image/", "*/*x", "text plain"])
    def test_invalid_mode_raises(self, mode):
        """Neither a short name nor a media type."""
        with pytest.raises(ValidationError, match="Invalid mode"):
            AgentConfig(path="my.module:Agent", input_modes=[mode])

    def test_empty_modes_raises(self):
        """AgentConfig raises ValidationError when modes list is empty."""
        with pytest.raises(ValidationError):
            AgentConfig(path="my.module:Agent", input_modes=[])


class TestAgentConfigCapabilities:
    def test_an_agent_streams_by_default(self):
        assert AgentConfig(path="m:agent").capabilities.streaming is True

    def test_an_agent_may_say_it_does_not_stream(self):
        config = AgentConfig(path="m:agent", capabilities={"streaming": False})
        assert config.capabilities.streaming is False

    def test_an_unknown_capability_is_refused(self):
        with pytest.raises(ValidationError, match="push_notifications"):
            AgentConfig(path="m:agent", capabilities={"push_notifications": False})


class TestAgentConfigSkills:
    def test_unique_skill_ids_accepted(self):
        """AgentConfig accepts a list of skills with unique IDs."""
        skills = [
            AgentSkill(id="skill-a", name="A"),
            AgentSkill(id="skill-b", name="B"),
        ]
        agent = AgentConfig(path="my.module:Agent", skills=skills)
        assert len(agent.skills) == 2

    def test_duplicate_skill_ids_raises(self):
        """AgentConfig raises ValidationError with 'unique' for skills with duplicate IDs."""
        skills = [
            AgentSkill(id="skill-a", name="First"),
            AgentSkill(id="skill-a", name="Duplicate"),
        ]
        with pytest.raises(ValidationError, match="unique"):
            AgentConfig(path="my.module:Agent", skills=skills)


class TestAgentConfigConfiguration:
    def test_none_value_becomes_default_field(self):
        """AgentConfig converts None configuration values to a default ConfigurationField."""
        agent = AgentConfig(path="my.module:Agent", configuration={"key": None})
        assert isinstance(agent.configuration["key"], ConfigurationField)

    def test_dict_value_converted_to_configuration_field(self):
        """AgentConfig converts a dict configuration value to a ConfigurationField instance."""
        agent = AgentConfig(
            path="my.module:Agent",
            configuration={"key": {"type": "integer", "required": True}},
        )
        field = agent.configuration["key"]
        assert isinstance(field, ConfigurationField)
        assert field.type == ConfigurationType.INTEGER
        assert field.required is True

    def test_invalid_field_type_raises(self):
        """AgentConfig raises ValidationError for configuration values that are not dicts or fields."""
        with pytest.raises(ValidationError):
            AgentConfig(path="my.module:Agent", configuration={"key": 42})

    def test_llm_field_is_a_distinct_non_string_schema_type(self):
        """AgentConfig preserves the LLM selector discriminator."""
        agent = AgentConfig(
            path="my.module:Agent",
            configuration={"model": {"type": "llm"}},
        )

        assert agent.configuration["model"].type == ConfigurationType.LLM

    def test_top_level_secret_field_uses_dedicated_type(self):
        """AgentConfig accepts the dedicated secret field type."""
        agent = AgentConfig(
            path="my.module:Agent",
            configuration={
                "api_key": {"type": "secret"},
            },
        )

        assert agent.configuration["api_key"].type == ConfigurationType.SECRET

    @pytest.mark.parametrize(
        "metadata",
        [
            {"default": "plaintext"},
            {"min": 1},
            {"max": 10},
            {"min_length": 1},
            {"max_length": 10},
            {"enum": ["one"]},
            {"items": {"type": "string"}},
        ],
    )
    def test_secret_field_rejects_literal_metadata(self, metadata):
        """Secret declarations cannot carry literal validation metadata."""
        with pytest.raises(ValidationError, match="literal metadata"):
            ConfigurationField(
                type=ConfigurationType.SECRET,
                **metadata,
            )

    @pytest.mark.parametrize(
        "field_type,items",
        [
            ("array", {"type": "secret"}),
            ("object", {"api_key": {"type": "secret"}}),
        ],
    )
    def test_nested_secret_field_is_rejected(self, field_type, items):
        """Secret declarations must remain top-level."""
        with pytest.raises(ValidationError, match="must be top-level"):
            ConfigurationField(type=field_type, items=items)

    def test_legacy_secret_property_is_rejected(self):
        """The removed string policy property is not accepted."""
        with pytest.raises(ValidationError):
            ConfigurationField(type=ConfigurationType.STRING, secret="true")


class TestAionConfig:
    def test_dict_of_agent_configs(self):
        """AionConfig accepts a dict of agent config dicts keyed by agent id."""
        config = AionConfig(agents={"agent1": {"path": "my.module:Agent"}})
        assert "agent1" in config.agents

    def test_a_list_of_agents_is_not_a_configuration(self):
        """`agents` is a mapping of agent id to agent, and only that.

        A list used to be accepted and keyed by name or by position. It was
        never documented, so nothing told an author which of the two shapes
        was the real one - and a config format with an undocumented second
        spelling is the thing `extra="forbid"` exists to stop.
        """
        with pytest.raises(ValidationError, match="mapping of agent ID"):
            AionConfig(agents=[{"path": "my.module:Agent", "name": "MyAgent"}])  # type: ignore

    def test_get_agent_returns_config(self):
        """get_agent returns the AgentConfig for a known id and None for an unknown id."""
        config = AionConfig(agents={"a1": {"path": "my.module:A"}})
        assert config.get_agent("a1") is not None
        assert config.get_agent("missing") is None

    def test_list_agents_returns_keys(self):
        """list_agents returns all agent keys in the config."""
        config = AionConfig(agents={"a": {"path": "x"}, "b": {"path": "y"}})
        assert set(config.list_agents()) == {"a", "b"}

    def test_invalid_agents_type_raises(self):
        """AionConfig raises ValidationError when agents is not a dict or list."""
        with pytest.raises(ValidationError):
            AionConfig(agents="not-a-dict-or-list")  # type: ignore[arg-type]


class TestConfigurationFieldItems:
    def test_array_items_accepted_as_dict(self):
        """ConfigurationField accepts a dict as items for an array type."""
        field = ConfigurationField(type=ConfigurationType.ARRAY, items={"type": "string"})
        assert isinstance(field.items, ConfigurationField)

    def test_object_items_accepted_as_dict_of_fields(self):
        """ConfigurationField accepts a dict of field specs as items for an object type."""
        field = ConfigurationField(
            type=ConfigurationType.OBJECT,
            items={"name": {"type": "string"}, "age": {"type": "integer"}},
        )
        assert isinstance(field.items, dict)
        assert "name" in field.items

    def test_items_on_non_array_or_object_raises(self):
        """ConfigurationField raises ValidationError when items is set on a non-array/object type."""
        with pytest.raises(ValidationError):
            ConfigurationField(type=ConfigurationType.STRING, items={"type": "string"})

    def test_array_items_as_configuration_field_instance(self):
        """ConfigurationField accepts a ConfigurationField instance as items for an array type."""
        item_field = ConfigurationField(type=ConfigurationType.INTEGER)
        field = ConfigurationField(type=ConfigurationType.ARRAY, items=item_field)
        assert isinstance(field.items, ConfigurationField)
        assert field.items.type == ConfigurationType.INTEGER

    def test_object_items_as_configuration_field_instances(self):
        """ConfigurationField accepts ConfigurationField instances as values in an object items dict."""
        field = ConfigurationField(
            type=ConfigurationType.OBJECT,
            items={"x": ConfigurationField(type=ConfigurationType.FLOAT)},
        )
        assert isinstance(field.items, dict)
        assert isinstance(field.items["x"], ConfigurationField)

    def test_object_items_none_value_becomes_default_field(self):
        """ConfigurationField converts a None value in an object items dict to a default field."""
        field = ConfigurationField(
            type=ConfigurationType.OBJECT,
            items={"x": None},
        )
        assert isinstance(field.items["x"], ConfigurationField)

    def test_object_items_invalid_value_raises(self):
        """ConfigurationField raises ValidationError for non-field values in an object items dict."""
        with pytest.raises(ValidationError):
            ConfigurationField(
                type=ConfigurationType.OBJECT,
                items={"x": 42},
            )


class TestConfigurationFieldConstraints:
    def test_all_constraint_fields_stored(self):
        """ConfigurationField stores all constraint fields (min, max, lengths, enum, required, nullable, default)."""
        field = ConfigurationField(
            type=ConfigurationType.INTEGER,
            min=0,
            max=100,
            min_length=1,
            max_length=255,
            enum=[1, 2, 3],
            required=True,
            nullable=False,
            default="hello",
        )
        assert field.min == 0
        assert field.max == 100
        assert field.min_length == 1
        assert field.max_length == 255
        assert field.enum == [1, 2, 3]
        assert field.required is True
        assert field.nullable is False
        assert field.default == "hello"


class TestConfigurationFieldEnum:
    @pytest.mark.parametrize(
        "field_type,enum,expected",
        [
            (ConfigurationType.STRING, ["concise", "detailed"], ["concise", "detailed"]),
            (None, ["concise"], ["concise"]),
            (ConfigurationType.INTEGER, [1, 3, 5], [1, 3, 5]),
            (ConfigurationType.INTEGER, ["1", "3"], [1, 3]),
            (ConfigurationType.INTEGER, [2.0], [2]),
            (ConfigurationType.FLOAT, [0.5, 1], [0.5, 1.0]),
            (ConfigurationType.FLOAT, ["0.5"], [0.5]),
        ],
    )
    def test_enum_values_take_the_field_type(self, field_type, enum, expected):
        """An enum lists values of the field's type; a number written as a string becomes that number."""
        field = ConfigurationField(type=field_type, enum=enum)
        assert field.enum == expected
        assert [type(value) for value in field.enum] == [type(value) for value in expected]

    @pytest.mark.parametrize(
        "field_type,enum,message",
        [
            (ConfigurationType.STRING, [1], "must be strings for a field of type 'string', got 1"),
            (ConfigurationType.INTEGER, ["few"], "must be integers for a field of type 'integer', got 'few'"),
            (ConfigurationType.INTEGER, [1.5], "must be integers for a field of type 'integer', got 1.5"),
            (ConfigurationType.FLOAT, ["high"], "must be numbers for a field of type 'float', got 'high'"),
        ],
    )
    def test_enum_value_of_another_type_raises(self, field_type, enum, message):
        """An enum value that is not of the field's type is refused."""
        with pytest.raises(ValidationError, match=message):
            ConfigurationField(type=field_type, enum=enum)

    def test_boolean_is_not_an_enum_value(self):
        """A boolean is not a value of an integer field's enum."""
        with pytest.raises(ValidationError):
            ConfigurationField(type=ConfigurationType.INTEGER, enum=[True])

    def test_array_item_enum_takes_the_item_type(self):
        """The enum of an array's items lists values of the item type."""
        field = ConfigurationField(
            type=ConfigurationType.ARRAY,
            items={"type": "integer", "enum": [1, 2]},
        )
        assert field.items.enum == [1, 2]


class TestConfigurationFieldModelDump:
    def test_dump_array_field_serializes_items(self):
        """model_dump for an array field serializes items as a nested dict."""
        field = ConfigurationField(
            type=ConfigurationType.ARRAY,
            items={"type": "integer"},
        )
        data = field.model_dump()
        assert data["type"] == "array"
        assert isinstance(data["items"], dict)

    def test_dump_object_field_serializes_items(self):
        """model_dump for an object field serializes items as a dict containing field specs."""
        field = ConfigurationField(
            type=ConfigurationType.OBJECT,
            items={"name": {"type": "string"}},
        )
        data = field.model_dump()
        assert isinstance(data["items"], dict)
        assert "name" in data["items"]

    def test_dump_without_items_has_none_items(self):
        """model_dump for a field without items has None for the items key."""
        field = ConfigurationField(type=ConfigurationType.STRING)
        data = field.model_dump()
        assert data["items"] is None


class TestAgentConfigConfigurationEdgeCases:
    def test_configuration_none_becomes_empty_dict(self):
        """AgentConfig converts a None configuration to an empty dict."""
        agent = AgentConfig(path="m:A", configuration=None)
        assert agent.configuration == {}

    def test_configuration_non_dict_becomes_empty_dict(self):
        """AgentConfig silently converts a non-dict configuration to an empty dict."""
        # Validator silently converts non-dict to empty dict
        agent = AgentConfig(path="m:A", configuration="not-a-dict")  # type: ignore
        assert agent.configuration == {}

    def test_configuration_field_instance_accepted_directly(self):
        """AgentConfig accepts a ConfigurationField instance directly in the configuration dict."""
        cf = ConfigurationField(type=ConfigurationType.INTEGER, required=True)
        agent = AgentConfig(path="m:A", configuration={"count": cf})
        assert agent.configuration["count"] is cf

    def test_configuration_invalid_value_raises(self):
        """AgentConfig raises ValidationError for a configuration value that is an integer."""
        with pytest.raises(ValidationError):
            AgentConfig(path="m:A", configuration={"k": 123})


class TestAionConfigAgentsEdgeCases:
    def test_agents_none_becomes_empty_dict(self):
        """AionConfig converts None agents to an empty dict."""
        config = AionConfig(agents=None)  # type: ignore
        assert config.agents == {}

    def test_agents_dict_with_agent_config_instance(self):
        """AionConfig accepts an AgentConfig instance directly as a dict value."""
        agent = AgentConfig(path="m:A", name="MyAgent")
        config = AionConfig(agents={"my": agent})
        assert config.agents["my"] is agent

    def test_agents_dict_invalid_value_type_raises(self):
        """A value that is not an agent is rejected where it stands."""
        with pytest.raises(ValidationError) as failure:
            AionConfig(agents={"bad": 42})  # type: ignore
        assert failure.value.errors()[0]["loc"][:2] == ("agents", "bad")

    def test_a_bad_agent_field_is_reported_at_its_own_location(self):
        """The error names the agent and the field, not just `agents`.

        This is what the reader turns into the message a person reads, so the
        location has to survive validation rather than being flattened into
        one value error carrying a pydantic dump.
        """
        with pytest.raises(ValidationError) as failure:
            AionConfig(agents={"bad": {"path": "m:A", "version": "not-semver"}})
        assert failure.value.errors()[0]["loc"][:3] == ("agents", "bad", "version")

    def test_empty_agents_dict(self):
        """AionConfig with an empty agents dict has no agents and list_agents returns []."""
        config = AionConfig(agents={})
        assert config.agents == {}
        assert config.list_agents() == []

    def test_get_agent_from_multiple(self):
        """get_agent returns the correct AgentConfig for each key and None for missing keys."""
        config = AionConfig(agents={
            "a": {"path": "m:A"},
            "b": {"path": "m:B"},
        })
        assert config.get_agent("a").path == "m:A"
        assert config.get_agent("b").path == "m:B"
        assert config.get_agent("c") is None
