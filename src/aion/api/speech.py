"""Discover recorded-audio operations using an Aion-configured model client."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, BinaryIO, Literal, NotRequired, TypedDict, cast
from uuid import UUID
from urllib.parse import quote

from openai import AsyncOpenAI, OpenAI

from .callback_errors import reraise_callback_error
from .model_service_client import aion_model_request_headers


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


def _transcription(model, recording, file_id, version_id, filename, media_type, response_format, timings, language):
    if (recording is None) == (file_id is None) or (version_id is not None and file_id is None):
        raise ValueError("Provide one recording or a file_id with optional version_id")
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
        body["fileId"] = str(file_id)
        if version_id is not None:
            body["versionId"] = str(version_id)
    else:
        headers["Content-Type"] = "multipart/form-data"
        files = {"file": (filename, recording, media_type)}
    return {"cast_to": dict[str, Any], "body": body, "files": files, "options": {"headers": headers}}


def transcribe_audio(
    client: OpenAI, model: str, *, recording: bytes | BinaryIO | None = None,
    file_id: UUID | str | None = None, version_id: UUID | str | None = None,
    filename: str = "recording", media_type: str = "application/octet-stream",
    response_format: Literal["json", "verbose_json"] | None = None,
    timestamp_granularities: Sequence[Literal["word", "segment"]] = (), language: str | None = None,
) -> Transcript:
    """Transcribe a WAV or MP3 stream, or a readable Aion file ID. Omitting version_id selects its latest version.

    Pass a caller-owned open binary file or bytes to upload it. For timing, set
    response_format to verbose_json and select the desired granularities.
    The caller owns its file handle. This method makes one paid attempt.
    """
    options = _transcription(model, recording, file_id, version_id, filename, media_type,
                             response_format, timestamp_granularities, language)
    try:
        return cast(Transcript, client.with_options(max_retries=0).post("/audio/transcriptions", **options))
    except Exception as exc:
        reraise_callback_error(exc)
        raise


async def transcribe_audio_async(
    client: AsyncOpenAI, model: str, *, recording: bytes | BinaryIO | None = None,
    file_id: UUID | str | None = None, version_id: UUID | str | None = None,
    filename: str = "recording", media_type: str = "application/octet-stream",
    response_format: Literal["json", "verbose_json"] | None = None,
    timestamp_granularities: Sequence[Literal["word", "segment"]] = (), language: str | None = None,
) -> Transcript:
    """Transcribe one recording asynchronously with the same source, timing and retry rules."""
    options = _transcription(model, recording, file_id, version_id, filename, media_type,
                             response_format, timestamp_granularities, language)
    try:
        return cast(Transcript, await client.with_options(max_retries=0).post("/audio/transcriptions", **options))
    except Exception as exc:
        reraise_callback_error(exc)
        raise
