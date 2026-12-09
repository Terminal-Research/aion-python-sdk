"""Exercise the actual OpenAI request builder against a local transport."""

from __future__ import annotations


import httpx
import pytest
from openai import AsyncOpenAI, OpenAI

from aion.api import speech

MODEL = "elevenlabs/eleven-v4"


@pytest.fixture(autouse=True)
def attribution(monkeypatch):
    monkeypatch.setattr(speech, "aion_model_request_headers", lambda: {"Aion-Usage-Attribution": "request-scope"})


def http_client(handler):
    return OpenAI(base_url="https://aion.test/v1", api_key="test-only",
                  http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def async_client(handler):
    return AsyncOpenAI(base_url="https://aion.test/v1", api_key="test-only",
                       http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def catalog(request):
    assert request.headers["Aion-Usage-Attribution"] == "request-scope"
    assert request.headers["Authorization"] == "Bearer test-only"
    if request.url.path == "/v1/audio/transcriptions/models":
        return httpx.Response(200, json={"data": [{"id": "provider/transcribe"}]})
    model = {"id": MODEL, "voices": None}
    if request.url.path == "/v1/audio/speech/models":
        return httpx.Response(200, json={"data": [model]})
    assert request.url.path == "/v1/audio/speech/models/" + MODEL
    return httpx.Response(200, json=model)


def test_discovery_distinguishes_operations_and_retains_unknown_metadata():
    with http_client(catalog) as client:
        assert speech.list_transcription_models(client)[0]["id"] == "provider/transcribe"
        assert speech.list_speech_models(client)[0]["id"] == MODEL
        assert speech.get_speech_model(client, MODEL)["voices"] is None


@pytest.mark.asyncio
async def test_async_discovery_uses_same_catalog_ids():
    async with async_client(catalog) as client:
        assert (await speech.list_transcription_models_async(client))[0]["id"] == "provider/transcribe"
        assert (await speech.list_speech_models_async(client))[0]["id"] == MODEL
        assert (await speech.get_speech_model_async(client, MODEL))["voices"] is None
