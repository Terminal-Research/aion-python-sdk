"""Parameter models for the Context extension's RPC methods.

``GetContexts``, ``GetContext`` and ``DeleteContext`` take these objects as
JSON-RPC ``params`` and as HTTP+JSON request bodies. Validation failures are
answered as invalid params (JSON-RPC ``-32602``, HTTP ``400``).

See: https://docs.aion.to/a2a/extensions/aion/context/1.0.0
"""

from base64 import urlsafe_b64encode, b64decode
from datetime import datetime
import json
from typing import Any, Dict, Optional

from pydantic import Field, PrivateAttr, field_validator, model_validator

from aion.core.a2a import A2ABaseModel

__all__ = [
    "CONTEXT_OFFSET_MAX",
    "CONTEXT_PAGE_DEFAULT",
    "CONTEXT_PAGE_MAX",
    "DeleteContextParams",
    "GetContextParams",
    "GetContextsParams",
]

CONTEXT_PAGE_DEFAULT = 50
"""Page size used when a request omits ``historyLength``."""

CONTEXT_PAGE_MAX = 100
"""Largest ``historyLength`` a request may ask for."""

CONTEXT_OFFSET_MAX = 2**31 - 1
"""Largest ``historyOffset``: anything beyond is no position a store can reach."""


def _require_context_id(value: str) -> str:
    if not value.strip():
        raise ValueError("contextId must not be blank")
    return value


class GetContextsParams(A2ABaseModel):
    """Parameters for ``GetContexts``: one newest-first page of the caller's contexts."""

    history_length: int = Field(
        default=CONTEXT_PAGE_DEFAULT,
        ge=0,
        le=CONTEXT_PAGE_MAX,
        description="Contexts to return.",
    )
    history_offset: int = Field(
        default=0,
        ge=0,
        le=CONTEXT_OFFSET_MAX,
        description="Newest contexts to skip.",
    )
    metadata: Optional[Dict[str, Any]] = Field(default=None, description="Request metadata.")


def context_page_token(context_id: str, created_at: datetime, task_id: str) -> str:
    """Encode the exclusive creation key for the next page of this context."""
    fields = json.dumps([context_id, created_at.isoformat(), task_id], separators=(",", ":"))
    return urlsafe_b64encode(fields.encode()).decode().rstrip("=")


class GetContextParams(A2ABaseModel):
    """Request one newest-relative page of whole tasks in a caller-visible context."""

    context_id: str = Field(..., description="Caller-visible context identifier.")
    page_size: int = Field(default=CONTEXT_PAGE_DEFAULT, ge=1, le=CONTEXT_PAGE_MAX)
    page_token: Optional[str] = Field(default=None, description="Continuation token for older tasks.")
    include_artifacts: bool = Field(default=False, description="Include artifacts on each task.")
    metadata: Optional[Dict[str, Any]] = Field(default=None, description="Request metadata.")
    _before: Optional[tuple[datetime, str]] = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _validate_page(self) -> "GetContextParams":
        _require_context_id(self.context_id)
        if self.page_token:
            token = self.page_token
            try:
                fields = json.loads(b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True))
                if not isinstance(fields, list) or len(fields) != 3:
                    raise ValueError()
                context, timestamp, task_id = fields
                created = datetime.fromisoformat(timestamp)
                if context != self.context_id or created.tzinfo is None or not isinstance(task_id, str) or not task_id:
                    raise ValueError()
                self._before = (created, task_id)
            except (ValueError, TypeError, UnicodeError) as error:
                raise ValueError("Invalid pageToken for this context") from error
        return self

    @property
    def before(self) -> Optional[tuple[datetime, str]]:
        """Exclusive creation key named by the continuation token."""
        return self._before


class DeleteContextParams(A2ABaseModel):
    """Parameters for ``DeleteContext``."""

    context_id: str = Field(..., description="Caller-visible context identifier.")
    metadata: Optional[Dict[str, Any]] = Field(default=None, description="Request metadata.")

    @field_validator("context_id")
    @classmethod
    def _context_id_not_blank(cls, value: str) -> str:
        return _require_context_id(value)
