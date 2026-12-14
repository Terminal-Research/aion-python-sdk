"""Validate file and revision identifiers shared by media requests."""

from uuid import UUID

from aion.core.exceptions import AionFileValidationError


def file_uuid(value: UUID | str, field: str) -> str:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str):
        try:
            return str(UUID(value))
        except ValueError:
            pass
    raise AionFileValidationError(f"{field} must be a UUID")
