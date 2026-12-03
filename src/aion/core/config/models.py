"""Configuration schema models and types.

Defines Pydantic models for representing configuration fields, schemas, and metadata.
"""

import re
from enum import Enum
from typing import List, Dict, Any, Optional, Union
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    StrictStr,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

MODE_MEDIA_TYPES = {
    "text": "text/plain",
    "json": "application/json",
    "image": "image/*",
    "audio": "audio/*",
    "video": "video/*",
}
"""The media type each short mode name of ``aion.yaml`` stands for."""

_MEDIA_TYPE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]*/(\*|[a-z0-9][a-z0-9!#$&^_.+-]*)$")


class ConfigurationType(str, Enum):
    """Supported configuration types."""
    STRING = "string"
    SECRET = "secret"
    LLM = "llm"
    INTEGER = "integer"
    FLOAT = "float"
    BOOLEAN = "boolean"
    ARRAY = "array"
    OBJECT = "object"


_ENUM_VALUES: Dict[ConfigurationType, tuple[TypeAdapter, str]] = {
    ConfigurationType.STRING: (TypeAdapter(StrictStr), "strings"),
    ConfigurationType.INTEGER: (TypeAdapter(int), "integers"),
    ConfigurationType.FLOAT: (TypeAdapter(float), "numbers"),
}
"""The type each value of ``enum`` takes in a field of a type that has one,
and its name for an error message."""


class ConfigurationField(BaseModel):
    """Describe one semantic agent configuration field.

    ``secret`` is a dedicated top-level field type. It cannot declare literal
    validation metadata or appear inside arrays or objects. Other field types
    always use literal configuration values.

    ``enum`` lists the values a deployer may choose from, in the field's own
    type: strings for a ``string`` field, integers for an ``integer`` field and
    numbers for a ``float`` field. A number written as a string, such as
    ``"3"``, becomes that number in a numeric field. The other types do not use
    ``enum``.
    """

    model_config = ConfigDict(extra="forbid")

    description: str = Field(default="", description="Description of the configuration field")
    default: Optional[Any] = Field(
        default=None,
        description="Literal declaration default for this field",
    )
    required: bool = Field(default=False, description="Whether this field is required")
    nullable: bool = Field(default=True, description="Whether this field can be null")
    type: Optional[ConfigurationType] = Field(
        default=ConfigurationType.STRING,
        description="Type of the configuration field")
    # Numeric constraints
    min: Optional[Union[int, float]] = Field(default=None, description="Minimum value for numeric types")
    max: Optional[Union[int, float]] = Field(default=None, description="Maximum value for numeric types")

    # String/Array length constraints
    min_length: Optional[int] = Field(default=None, description="Minimum length for strings/arrays")
    max_length: Optional[int] = Field(default=None, description="Maximum length for strings/arrays")

    # Enum validation
    enum: Optional[List[Union[StrictStr, StrictInt, StrictFloat]]] = Field(
        default=None,
        description=(
            "List of allowed values: strings for a string field, integers for "
            "an integer field, numbers for a float field"
        ),
    )

    # Unified validation for arrays and objects
    items: Optional[Union['ConfigurationField', Dict[str, 'ConfigurationField']]] = Field(
        default=None,
        description="For arrays: schema of array items. For objects: dictionary of property schemas")

    @field_validator('items', mode='before')
    @classmethod
    def validate_items(cls, value, info):
        """Validate items configuration for arrays and objects."""
        if value is None:
            return None

        field_type = info.data.get('type')

        if field_type == ConfigurationType.SECRET:
            raise ValueError(
                "Secret fields cannot declare literal metadata: items"
            )
        elif field_type == ConfigurationType.ARRAY:
            # For arrays, items should be a single ConfigurationField
            if isinstance(value, ConfigurationField):
                return value
            elif isinstance(value, dict):
                try:
                    return ConfigurationField(**value)
                except Exception as e:
                    raise ValueError(f"Invalid array item schema: {e}")
            else:
                raise ValueError("Array items must be a ConfigurationField instance or dict")

        elif field_type == ConfigurationType.OBJECT:
            # For objects, items should be a dictionary of ConfigurationField
            if not isinstance(value, dict):
                raise ValueError("Object items must be a dictionary")

            result = {}
            for key, prop_value in value.items():
                if isinstance(prop_value, ConfigurationField):
                    result[key] = prop_value
                elif isinstance(prop_value, dict):
                    try:
                        result[key] = ConfigurationField(**prop_value)
                    except Exception as e:
                        raise ValueError(f"Invalid property field '{key}': {e}")
                elif prop_value is None:
                    result[key] = ConfigurationField()
                else:
                    raise ValueError(f"Property '{key}' must be a ConfigurationField instance, dict, or None")

            return result

        else:
            # For other types, items should not be used
            if value is not None:
                raise ValueError(f"Items field is only valid for array and object types, got {field_type}")
            return None

    @model_validator(mode="after")
    def validate_enum_values(self) -> "ConfigurationField":
        """Check that each ``enum`` value has the field's type.

        Returns:
            The configuration field, with numbers written as strings in a
            numeric field's ``enum`` turned into numbers.

        Raises:
            ValueError: If a value does not have the field's type.
        """
        field_type = self.type or ConfigurationType.STRING
        if self.enum is None or field_type not in _ENUM_VALUES:
            return self
        adapter, kind = _ENUM_VALUES[field_type]
        values = []
        for value in self.enum:
            try:
                values.append(adapter.validate_python(value))
            except ValidationError:
                raise ValueError(
                    f"enum values must be {kind} for a field of type "
                    f"'{field_type.value}', got {value!r}"
                ) from None
        self.enum = values
        return self

    @model_validator(mode="after")
    def validate_secret_field(self) -> "ConfigurationField":
        """Validate the dedicated secret field constraints.

        Returns:
            The validated configuration field.

        Raises:
            ValueError: If a secret field declares literal metadata or appears
                in a nested location.
        """
        if self.type == ConfigurationType.SECRET:
            invalid_fields = {
                "default",
                "min",
                "max",
                "min_length",
                "max_length",
                "enum",
                "items",
            } & self.model_fields_set
            if invalid_fields:
                names = ", ".join(sorted(invalid_fields))
                raise ValueError(
                    f"Secret fields cannot declare literal metadata: {names}"
                )

        nested_fields = []
        if isinstance(self.items, ConfigurationField):
            nested_fields.append(self.items)
        elif isinstance(self.items, dict):
            nested_fields.extend(self.items.values())
        if any(field.type == ConfigurationType.SECRET for field in nested_fields):
            raise ValueError("Secret fields must be top-level")

        return self

    def model_dump(self, **kwargs) -> Dict[str, Any]:
        """Custom model dump that handles nested ConfigurationField objects."""
        data = super().model_dump(**kwargs)

        # Convert nested ConfigurationField objects in items
        if data.get('items'):
            if isinstance(data['items'], dict):
                # Object type - convert each property
                items_dict = {}
                for key, field in data['items'].items():
                    if isinstance(field, ConfigurationField):
                        items_dict[key] = field.model_dump(**kwargs)
                    else:
                        items_dict[key] = field
                data['items'] = items_dict
            elif isinstance(data['items'], ConfigurationField):
                # Array type - convert the item schema
                data['items'] = data['items'].model_dump(**kwargs)

        return data


class AgentSkill(BaseModel):
    """Agent skill configuration."""
    id: str = Field(..., description="Unique identifier for the skill")
    name: str = Field(..., description="Human-readable name of the skill")
    description: str = Field(default="", description="Detailed description of the skill")
    tags: List[str] = Field(default_factory=list, description="Tags categorizing the skill")
    examples: List[str] = Field(default_factory=list, description="Example usage patterns")


class AgentCapabilitiesConfig(BaseModel):
    """What the agent offers its clients, as its A2A card announces it.

    The server owns the rest of the card's capabilities: push notifications,
    the extensions it advertises and the extended card are the same for every
    agent it serves.
    """

    model_config = ConfigDict(extra="forbid")

    streaming: bool = Field(
        default=True,
        description="Whether the agent streams its answer. With false the card "
                    "says so, the server refuses SendStreamingMessage and "
                    "SubscribeToTask, and the model's answer reaches the task "
                    "whole instead of in chunks.",
    )


class AgentConfig(BaseModel):
    """Configuration for an agent."""

    model_config = ConfigDict(
        extra="forbid",
        use_enum_values=True,
        validate_assignment=True,
    )

    # Required fields
    path: str = Field(..., description="Path to agent class, function, or graph instance")

    # Optional metadata with defaults
    name: str = Field(
        default="Agent",
        description="Human-readable name of the agent")

    description: str = Field(
        default="",
        description="Detailed description of the agent")

    version: str = Field(
        default="1.0.0",
        description="Agent version")

    skills: List[AgentSkill] = Field(
        default_factory=list,
        description="List of agent skills")

    # Input/output modes, as media types. ``aion.yaml`` may also name them by
    # the short names of MODE_MEDIA_TYPES.
    input_modes: List[str] = Field(
        default_factory=lambda: ["text/plain"],
        description="Media types the agent accepts")

    output_modes: List[str] = Field(
        default_factory=lambda: ["text/plain"],
        description="Media types the agent answers with")

    capabilities: AgentCapabilitiesConfig = Field(
        default_factory=AgentCapabilitiesConfig,
        description="What the agent offers its clients, as its A2A card announces it")

    # Additional configuration
    configuration: Dict[str, ConfigurationField] = Field(
        default_factory=dict,
        description="Additional configuration parameters")

    enabled_extensions: List[Union[str, Dict[str, Optional[Dict[str, Any]]]]] = Field(
        default_factory=list,
        description="Optional A2A extensions this agent additionally enables "
                    "(opt-in extensions, e.g. welcome messages and behavior evolution). "
                    "Each entry is the extension's URI, or a mapping of the URI "
                    "to the options of an executable extension; an empty block "
                    "keeps the defaults. Extensions that are enabled by default "
                    "(e.g. distribution, messaging) are unaffected by this list.")

    @field_validator('enabled_extensions')
    @classmethod
    def validate_enabled_extensions(cls, value):
        """Check that each entry names one extension, and none is listed twice."""
        seen: set[str] = set()
        for entry in value:
            if isinstance(entry, dict):
                if len(entry) != 1:
                    raise ValueError(
                        "an enabled_extensions entry with options maps exactly one "
                        f"extension URI to its options, got {sorted(entry)}"
                    )
                uri = next(iter(entry))
            else:
                uri = entry
            if not uri:
                raise ValueError("an enabled_extensions entry names no extension URI")
            if uri in seen:
                raise ValueError(f"the extension {uri} is listed in enabled_extensions twice")
            seen.add(uri)
        return value

    @property
    def enabled_extension_uris(self) -> List[str]:
        """The URIs ``enabled_extensions`` lists, in its order."""
        return [next(iter(entry)) if isinstance(entry, dict) else entry for entry in self.enabled_extensions]

    @property
    def extension_options(self) -> Dict[str, Dict[str, Any]]:
        """The options ``enabled_extensions`` gives each URI it lists; empty for a bare URI or an empty block."""
        options: Dict[str, Dict[str, Any]] = {}
        for entry in self.enabled_extensions:
            if isinstance(entry, dict):
                uri, block = next(iter(entry.items()))
                options[uri] = dict(block or {})
            else:
                options[entry] = {}
        return options

    @field_validator('configuration', mode='before')
    @classmethod
    def validate_configuration(cls, value):
        """Validate configuration dictionary and create default ConfigurationField for None values."""
        if value is None:
            return {}

        if not isinstance(value, dict):
            return {}

        result = {}
        for key, key_value in value.items():
            if key_value is None:
                # Create default ConfigurationField when value is None
                result[key] = ConfigurationField()
            elif isinstance(key_value, ConfigurationField):
                result[key] = key_value
            elif isinstance(key_value, dict):
                # If it's already a dict, validate it can create ConfigurationField
                try:
                    config_field = ConfigurationField(**key_value)
                    result[key] = config_field
                except Exception as e:
                    raise ValueError(f"Invalid configuration field '{key}': {e}")
            else:
                raise ValueError(f"Configuration field '{key}' must be a ConfigurationField instance, dict, or None")

        return result

    @field_validator('input_modes', 'output_modes')
    @classmethod
    def validate_modes(cls, value):
        """Read input/output modes as media types.

        A2A names a mode by its media type, and the agent card carries these
        lists as they are. A short name - ``text``, ``json``, ``image``,
        ``audio``, ``video`` - is read as the media type MODE_MEDIA_TYPES
        gives it; a media type, ``image/png`` or ``image/*``, is kept,
        lowercased. Duplicates are dropped, the first one kept in place.
        """
        if not value:
            raise ValueError("At least one mode must be specified")

        media_types = []
        for mode in value:
            media_type = MODE_MEDIA_TYPES.get(mode, mode.strip().lower())
            if not _MEDIA_TYPE.match(media_type):
                raise ValueError(
                    f"Invalid mode: {mode}. Name a media type such as image/png or image/*, "
                    f"or one of {', '.join(MODE_MEDIA_TYPES)}"
                )
            if media_type not in media_types:
                media_types.append(media_type)
        return media_types

    @field_validator('version')
    @classmethod
    def validate_version(cls, value):
        """Validate version format."""
        import re
        if not re.match(r'^\d+\.\d+\.\d+$', value):
            raise ValueError("Version must be in format X.Y.Z")
        return value

    @field_validator('skills')
    @classmethod
    def validate_skills(cls, value):
        """Validate skills have unique IDs."""
        if value:
            skill_ids = [skill.id for skill in value]
            if len(skill_ids) != len(set(skill_ids)):
                raise ValueError("Skill IDs must be unique")
        return value


class McpConfig(BaseModel):
    """Configuration for the MCP proxy `aion serve` mounts."""

    model_config = ConfigDict(extra="forbid")

    port: Optional[int] = Field(
        default=None,
        ge=1,
        le=65535,
        description="Local port of the MCP server to proxy. Without it, no proxy is mounted.",
    )


class AionConfig(BaseModel):
    """Main configuration for Aion system.

    Unknown keys are rejected rather than ignored. A key that is silently
    dropped reads as supported for as long as nobody checks what the server
    did with it. Every key this model declares is a key the SDK acts on.
    """

    model_config = ConfigDict(
        extra="forbid",
        use_enum_values=True,
        validate_assignment=True,
    )

    agents: Dict[str, AgentConfig] = Field(
        default_factory=dict,
        description="Dictionary of agent configurations mapped by agent ID"
    )

    mcp: Optional[McpConfig] = Field(
        default=None,
        description="MCP proxy configuration; without it, no proxy is mounted",
    )

    @field_validator('agents', mode='before')
    @classmethod
    def validate_agents(cls, value):
        """Accept a missing `agents` section, and insist the rest is a mapping.

        Each agent is left to the field's own type to validate, so a bad key
        inside one is reported at `agents -> <id> -> <key>` with its own error
        type. Building the AgentConfig here instead and re-raising the failure
        as text would collapse every one of those into a single value error on
        `agents` carrying a pydantic dump, which is what the reader would then
        have to show a person who typed one word wrong.
        """
        if value is None:
            return {}

        if not isinstance(value, dict):
            raise ValueError("Agents must be a mapping of agent ID to agent configuration")

        return value

    def get_agent(self, agent_id: str) -> Optional[AgentConfig]:
        """Get an agent configuration by ID."""
        return self.agents.get(agent_id)

    def list_agents(self) -> List[str]:
        """Get a list of all agent IDs."""
        return list(self.agents.keys())
