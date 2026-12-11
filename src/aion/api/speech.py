"""Discover recorded-audio models, transcribe recordings, and synthesize speech through Aion."""

from __future__ import annotations

import base64

from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import AbstractAsyncContextManager, AbstractContextManager, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from types import EllipsisType
from typing import TYPE_CHECKING, Any, BinaryIO, Literal, NotRequired, TypedDict, cast, overload
from uuid import UUID
from urllib.parse import quote

if TYPE_CHECKING:
    from openai import AsyncOpenAI, OpenAI

from aion.core.a2a.files import ConversationFile, media_type_of
from aion.core.exceptions import AionFileValidationError, AionSpeechStreamClosedError, AionTranscriptionFileError

from ._audio import chat_audio_format
from .callback_errors import reraise_callback_error
from .model_service_client import aion_model_request_headers


def chat_audio_part(data: bytes, *, media_type: str) -> dict[str, Any]:
    """Build a chat input_audio content part from a recording.

    Args:
        data: Nonempty encoded recording bytes.
        media_type: Audio MIME type, such as audio/mpeg or audio/wav.

    Returns:
        A content part ready to place beside text or images in a user message.

    Raises:
        AionFileValidationError: The recording is empty or its media type is invalid.
    """
    if not data:
        raise AionFileValidationError("data must contain a recording")
    return {"type": "input_audio", "input_audio": {
        "format": chat_audio_format(media_type), "data": base64.b64encode(data).decode("ascii"),
    }}


class SpeechEndpoint(TypedDict):
    """Controls that a single provider can fulfill together."""

    provider: str
    response_formats: list[str]
    voices: list[str] | None
    can_omit_voice: bool
    default_voice: str | None
    timestamp_granularities: list[str]
    languages: list[str] | None


class SpeechModel(TypedDict):
    """An admitted model. A null voice or language list means unpublished."""

    id: str
    name: str
    endpoints: list[SpeechEndpoint]
    input_formats: list[str] | None
    response_formats: list[str]
    voices: list[str] | None
    can_omit_voice: bool
    timestamp_granularities: list[str]
    languages: list[str] | None
    prices: list[dict[str, Any]]


def _model_path(model: str) -> str:
    parts = model.split("/")
    if not all(part and part not in {".", ".."} for part in parts):
        raise ValueError("Pass a full model ID from the speech catalog")
    return "/audio/speech/models/" + "/".join(quote(part, safe="") for part in parts)


def _get(client: OpenAI, path: str) -> dict[str, Any]:
    try:
        return client.get(path, cast_to=dict[str, Any], options={"headers": aion_model_request_headers()})
    except Exception as exc:
        reraise_callback_error(exc)
        raise


async def _get_async(client: AsyncOpenAI, path: str) -> dict[str, Any]:
    try:
        return await client.get(path, cast_to=dict[str, Any], options={"headers": aion_model_request_headers()})
    except Exception as exc:
        reraise_callback_error(exc)
        raise


def list_transcription_models(client: OpenAI) -> list[SpeechModel]:
    """List models for recorded speech-to-text with their supported timing options."""
    return cast(list[SpeechModel], _get(client, "/audio/transcriptions/models")["data"])


async def list_transcription_models_async(client: AsyncOpenAI) -> list[SpeechModel]:
    """List recorded-transcription models without blocking the event loop."""
    return cast(list[SpeechModel], (await _get_async(client, "/audio/transcriptions/models"))["data"])


def list_speech_models(client: OpenAI) -> list[SpeechModel]:
    """List synthesis models and their provider-specific formats and voices."""
    return cast(list[SpeechModel], _get(client, "/audio/speech/models")["data"])


async def list_speech_models_async(client: AsyncOpenAI) -> list[SpeechModel]:
    """List synthesis models without blocking the event loop."""
    return cast(list[SpeechModel], (await _get_async(client, "/audio/speech/models"))["data"])


def get_speech_model(client: OpenAI, model: str) -> SpeechModel:
    """Look up one synthesis model by its full catalog ID, including the slash."""
    return cast(SpeechModel, _get(client, _model_path(model)))


async def get_speech_model_async(client: AsyncOpenAI, model: str) -> SpeechModel:
    """Look up one synthesis model without blocking the event loop."""
    return cast(SpeechModel, await _get_async(client, _model_path(model)))


class TimedWord(TypedDict, total=False):
    """One provider word, measured in seconds from the start of the recording."""

    word: str
    start: float
    end: float
    confidence: float
    speaker: str


class TimedSegment(TypedDict, total=False):
    """One provider-defined phrase, with its original timing and speaker."""

    text: str
    start: float
    end: float
    speaker: str


class Transcript(TypedDict):
    """The text may be empty when no speech was found."""

    text: str
    words: NotRequired[list[TimedWord]]
    segments: NotRequired[list[TimedSegment]]


def _uuid(value: UUID | str, field: str) -> str:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str):
        try:
            return str(UUID(value))
        except ValueError:
            pass
    raise AionFileValidationError(f"{field} must be a UUID")


def _raise_transcription_error(error: Exception, body: dict) -> None:
    reraise_callback_error(error)
    if "fileId" in body:
        from openai import APIStatusError

        if isinstance(error, APIStatusError) and error.status_code in {400, 403, 404, 410, 413}:
            details = error.body if isinstance(error.body, dict) else {}
            if isinstance(details.get("error"), dict):
                details = details["error"]
            raise AionTranscriptionFileError(
                body["fileId"], body.get("versionId"), error.status_code,
                details.get("code"), details.get("message") or error.message,
            ) from error


def _transcription(model, recording, file_id, version_id, filename, media_type, response_format, timings, language):
    if version_id is not None and file_id is None:
        raise AionFileValidationError("version_id requires file_id")
    if (recording is None) == (file_id is None):
        raise AionFileValidationError("Provide exactly one of recording or file_id")
    if isinstance(recording, ConversationFile):
        stored = recording.stored
        if stored is not None:
            file_id, version_id = stored.file_id, stored.version_id
        elif recording.content is not None:
            filename = filename if filename is not None else recording.name
            media_type = media_type if media_type is not None else media_type_of(recording.part)
            recording = recording.content
        else:
            raise AionFileValidationError("Read the recording first or supply an Aion file_id")
    body = {"model": model}
    if response_format is not None:
        body["response_format"] = response_format
    if timings:
        if response_format != "verbose_json" or not set(timings) <= {"segment", "word"}:
            raise ValueError("Timestamp options require verbose_json and word or segment")
        body["timestamp_granularities"] = list(timings)
    if language is not None:
        body["language"] = language
    headers = dict(aion_model_request_headers())
    files = None
    if file_id is not None:
        body["fileId"] = _uuid(file_id, "file_id")
        if version_id is not None:
            body["versionId"] = _uuid(version_id, "version_id")
    else:
        headers["Content-Type"] = "multipart/form-data"
        files = {"file": (filename if filename is not None else "recording", recording,
                          media_type if media_type is not None else "application/octet-stream")}
    return {"cast_to": dict[str, Any], "body": body, "files": files, "options": {"headers": headers}}


def transcribe_audio(
    client: OpenAI, model: str, *, recording: bytes | BinaryIO | ConversationFile | None = None,
    file_id: UUID | str | None = None, version_id: UUID | str | None = None,
    filename: str | None = None, media_type: str | None = None,
    response_format: Literal["json", "verbose_json"] | None = None,
    timestamp_granularities: Sequence[Literal["word", "segment"]] = (), language: str | None = None,
) -> Transcript:
    """Transcribe a WAV or MP3 stream, or a readable Aion file ID. Omitting version_id selects its latest version.

    Pass bytes, a binary file handle, or a ConversationFile. A stored recording
    selects its exact version. File reference failures raise AionTranscriptionFileError. For timing, set
    response_format to verbose_json and select the desired granularities.
    The caller owns its file handle. This method makes one paid attempt.
    """
    options = _transcription(model, recording, file_id, version_id, filename, media_type,
                             response_format, timestamp_granularities, language)
    try:
        return cast(Transcript, client.with_options(max_retries=0).post("/audio/transcriptions", **options))
    except Exception as exc:
        _raise_transcription_error(exc, options["body"])
        raise


async def transcribe_audio_async(
    client: AsyncOpenAI, model: str, *, recording: bytes | BinaryIO | ConversationFile | None = None,
    file_id: UUID | str | None = None, version_id: UUID | str | None = None,
    filename: str | None = None, media_type: str | None = None,
    response_format: Literal["json", "verbose_json"] | None = None,
    timestamp_granularities: Sequence[Literal["word", "segment"]] = (), language: str | None = None,
) -> Transcript:
    """Transcribe one recording asynchronously with the same source, timing and retry rules."""
    options = _transcription(model, recording, file_id, version_id, filename, media_type,
                             response_format, timestamp_granularities, language)
    try:
        return cast(Transcript, await client.with_options(max_retries=0).post("/audio/transcriptions", **options))
    except Exception as exc:
        _raise_transcription_error(exc, options["body"])
        raise


@dataclass(frozen=True)
class _SpeechStream:
    content_type: str
    _closed: bool = field(default=False, init=False, compare=False, repr=False)

    @contextmanager
    def _open(self):
        try:
            yield self
        finally:
            object.__setattr__(self, "_closed", True)

    def _check_open(self) -> None:
        if self._closed:
            raise AionSpeechStreamClosedError("Read the audio inside its speech synthesis context")


@dataclass(frozen=True)
class SpeechStream(_SpeechStream):
    """The provider media type and a single-pass iterator of encoded audio bytes."""

    chunks: Iterator[bytes]

    def read(self) -> bytes:
        """Collect the remaining encoded bytes inside the synthesis context."""
        self._check_open()
        return b"".join(self.chunks)


@dataclass(frozen=True)
class AsyncSpeechStream(_SpeechStream):
    """The provider media type and an asynchronous iterator of encoded audio bytes."""

    chunks: AsyncIterator[bytes]

    async def read(self) -> bytes:
        """Collect the remaining encoded bytes inside the async synthesis context."""
        self._check_open()
        return b"".join([chunk async for chunk in self.chunks])


@dataclass(frozen=True)
class SpeechLinks:
    """A signed share URL, a protected download URL, their expiry in Unix seconds, and the audio media type."""

    url: str = field(repr=False)
    unsigned_url: str = field(repr=False)
    expires_at: int
    media_type: str

    @classmethod
    def _from_json(cls, payload: object) -> SpeechLinks:
        match payload:
            case {"url": str(url), "unsigned_url": str(protected), "expires_at": int(expiry), "media_type": str(mime)}:
                return cls(url, protected, expiry, mime)
        raise ValueError("The speech endpoint returned incomplete download links")


def _synthesis_options(model, text, voice, response_format, output_delivery) -> dict[str, Any]:
    from openai import omit

    if output_delivery is not ... and output_delivery not in ("stream", "url"):
        raise ValueError("output_delivery must be 'stream' or 'url'")
    return {
        "model": model, "input": text, "voice": voice if voice is not None else omit,
        "response_format": response_format if response_format is not None else omit,
        "extra_headers": aion_model_request_headers(),
        "extra_body": None if output_delivery is ... else {"output_delivery": output_delivery},
    }


@overload
def synthesize_speech(
    client: OpenAI, model: str, text: str, *, voice: str | None = None,
    response_format: str | None = None, output_delivery: Literal["stream"] = ...,
) -> AbstractContextManager[SpeechStream]: ...


@overload
def synthesize_speech(
    client: OpenAI, model: str, text: str, *, voice: str | None = None,
    response_format: str | None = None, output_delivery: Literal["url"],
) -> AbstractContextManager[SpeechLinks | SpeechStream]: ...


@contextmanager
def synthesize_speech(
    client: OpenAI, model: str, text: str, *, voice: str | None = None,
    response_format: str | None = None,
    output_delivery: Literal["stream", "url"] | EllipsisType = ...,
) -> Iterator[SpeechStream | SpeechLinks]:
    """Open a speech result. Exit the context to release a partially consumed response.

    Supply a voice listed by get_speech_model unless the endpoint permits omission.
    Omit response_format for the provider default. The default delivery yields
    a SpeechStream with chunks and read(). Set output_delivery="stream" to send
    that selection explicitly. With output_delivery="url", expect
    either SpeechLinks or a SpeechStream when the service delivers audio directly.
    """
    options = _synthesis_options(model, text, voice, response_format, output_delivery)
    try:
        with client.with_options(max_retries=0).audio.speech.with_streaming_response.create(**options) as response:
            media_type = response.headers.get("content-type", "")
            kind = media_type.partition(";")[0].strip().lower()
            if output_delivery == "url" and kind == "application/json":
                yield SpeechLinks._from_json(response.json())
            elif kind.startswith("audio/"):
                with SpeechStream(media_type, response.iter_bytes())._open() as stream:
                    yield stream
            else:
                raise ValueError("The speech endpoint returned an unexpected media type")
    except Exception as exc:
        reraise_callback_error(exc)
        raise


@overload
def synthesize_speech_async(
    client: AsyncOpenAI, model: str, text: str, *, voice: str | None = None,
    response_format: str | None = None, output_delivery: Literal["stream"] = ...,
) -> AbstractAsyncContextManager[AsyncSpeechStream]: ...


@overload
def synthesize_speech_async(
    client: AsyncOpenAI, model: str, text: str, *, voice: str | None = None,
    response_format: str | None = None, output_delivery: Literal["url"],
) -> AbstractAsyncContextManager[SpeechLinks | AsyncSpeechStream]: ...


@asynccontextmanager
async def synthesize_speech_async(
    client: AsyncOpenAI, model: str, text: str, *, voice: str | None = None,
    response_format: str | None = None,
    output_delivery: Literal["stream", "url"] | EllipsisType = ...,
) -> AsyncIterator[AsyncSpeechStream | SpeechLinks]:
    """Open a speech stream asynchronously, or request links with the same audio fallback."""
    options = _synthesis_options(model, text, voice, response_format, output_delivery)
    try:
        async with client.with_options(max_retries=0).audio.speech.with_streaming_response.create(**options) as response:
            media_type = response.headers.get("content-type", "")
            kind = media_type.partition(";")[0].strip().lower()
            if output_delivery == "url" and kind == "application/json":
                yield SpeechLinks._from_json(await response.json())
            elif kind.startswith("audio/"):
                with AsyncSpeechStream(media_type, response.iter_bytes())._open() as stream:
                    yield stream
            else:
                raise ValueError("The speech endpoint returned an unexpected media type")
    except Exception as exc:
        reraise_callback_error(exc)
        raise
