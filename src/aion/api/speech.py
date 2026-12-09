"""Discover recorded-audio operations using an Aion-configured model client."""

from __future__ import annotations

from typing import Any, TypedDict, cast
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
