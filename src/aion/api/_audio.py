"""Audio content types used in OpenAI-compatible chat messages."""

from aion.core.exceptions import AionFileValidationError


def chat_audio_format(media_type: str) -> str:
    """Return the chat wire format for an audio MIME type."""
    mime = media_type.partition(";")[0].strip().lower()
    kind, _, subtype = mime.partition("/")
    subtype = subtype.removeprefix("x-")
    if kind != "audio" or not subtype or "/" in subtype or any(c.isspace() for c in subtype):
        raise AionFileValidationError("media_type must be an audio MIME type")
    if subtype in {"wav", "wave", "vnd.wave"}:
        return "wav"
    return "mp3" if subtype == "mpeg" else subtype
