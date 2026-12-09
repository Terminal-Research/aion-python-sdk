"""Exercise the actual OpenAI request builder against a local transport."""

from __future__ import annotations


import json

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


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_local_and_saved_recordings(asynchronous):
    import email
    from email.policy import default
    from io import BytesIO

    file_id = "0884a038-773e-4ec4-9abc-938a2896835b"
    version = "788ed6ff-c236-47cd-b29f-215e2269c93c"
    routes = []

    def handler(request):
        assert request.url.path == "/v1/audio/transcriptions"
        assert request.headers["Aion-Usage-Attribution"] == "request-scope"
        if "multipart" in request.headers["content-type"]:
            msg = email.message_from_bytes(
                b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + request.content,
                policy=default,
            )
            parts = list(msg.iter_parts())
            sound = next(p for p in parts if p.get_filename())
            assert sound.get_filename() == "take.wav" and sound.get_content_type() == "audio/wav"
            assert sound.get_payload(decode=True) == b"recording"
            assert [p.get_payload().strip() for p in parts if p.get_param("name",header="Content-Disposition")
                    == "timestamp_granularities[]"] == ["word", "segment"]
            routes.append("upload")
        else:
            data = json.loads(request.content)
            assert data["fileId"] == file_id and "file" not in data
            routes.append(data.get("versionId"))
        return httpx.Response(200, json={"text": "", "segments": [], "words": []})

    args = [dict(recording=BytesIO(b"recording"), filename="take.wav", media_type="audio/wav"),
            dict(file_id=file_id), dict(file_id=file_id, version_id=version)]
    common = dict(response_format="verbose_json", timestamp_granularities=["word", "segment"])
    if asynchronous:
        async with async_client(handler) as client:
            for source in args:
                assert (await speech.transcribe_audio_async(client, MODEL, **common, **source))["text"] == ""
    else:
        with http_client(handler) as client:
            for source in args:
                assert speech.transcribe_audio(client, MODEL, **common, **source)["text"] == ""
    assert routes == ["upload", None, version]


def test_transcription_does_not_retry_ambiguous_provider_failure():
    from openai import InternalServerError

    calls = []
    with http_client(lambda request: calls.append(request) or httpx.Response(500)) as client:
        with pytest.raises(InternalServerError):
            speech.transcribe_audio(client, MODEL, file_id="test-file")
    assert len(calls) == 1
