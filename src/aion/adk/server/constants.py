"""Internal constants for aion.adk.server."""

from aion.db.postgres.constants import ADK_LEGACY_USER_ID as DEFAULT_USER_ID
from aion.db.postgres.constants import ADK_SCHEMA as AION_ADK_SCHEMA

FRAMEWORK = "adk"

MODEL_ERROR_ANSWER_KEY = "aion:model-error-answer"
"""The key in an event's ``custom_metadata`` that marks the response an
``on_model_error_callback`` gave in place of a model call that failed."""

__all__ = ["AION_ADK_SCHEMA", "DEFAULT_USER_ID", "FRAMEWORK", "MODEL_ERROR_ANSWER_KEY"]
