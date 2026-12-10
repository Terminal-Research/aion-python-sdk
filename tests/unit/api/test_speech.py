"""Exercise the actual OpenAI request builder against a local transport."""

from __future__ import annotations


import json

import httpx
import pytest
from openai import AsyncOpenAI, OpenAI

from aion.api import model_service_client, speech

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


@pytest.mark.asyncio
async def test_async_discovery_refreshes_the_runtime_credential(monkeypatch):
    tokens = iter(["first", "second"])
    observed = []

    async def next_token():
        return next(tokens)

    def respond(request):
        observed.append(request.headers["Authorization"])
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(model_service_client.aion_jwt_manager, "get_token", next_token)
    async with AsyncOpenAI(
        base_url="https://aion.test/v1",
        api_key=model_service_client.aion_jwt_api_key,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    ) as client:
        await speech.list_transcription_models_async(client)
        await speech.list_speech_models_async(client)
    assert observed == ["Bearer first", "Bearer second"]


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


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_synthesis_preserves_format_and_can_close_early(asynchronous):
    requests = []

    class Body(httpx.SyncByteStream, httpx.AsyncByteStream):
        closed = False
        def __iter__(self):
            yield b"first"
            yield b"second"
        async def __aiter__(self):
            for part in self:
                yield part
        def close(self):
            self.closed = True
        async def aclose(self):
            self.close()

    bodies = []
    def handler(request):
        data = json.loads(request.content)
        requests.append(data)
        assert request.url.path == "/v1/audio/speech"
        assert request.headers["Aion-Usage-Attribution"] == "request-scope"
        body = Body()
        bodies.append(body)
        mime = "audio/mpeg" if data.get("response_format") == "mp3" else "audio/pcm"
        return httpx.Response(200, headers={"content-type": mime}, stream=body)

    options = [{}, {"voice": "george", "response_format": "mp3"}]
    if asynchronous:
        async with async_client(handler) as client:
            for option in options:
                async with speech.synthesize_speech_async(client, MODEL, "Exact text.", **option) as stream:
                    assert stream.content_type == ("audio/mpeg" if option else "audio/pcm")
                    assert await anext(stream.chunks) == b"first"
    else:
        with http_client(handler) as client:
            for option in options:
                with speech.synthesize_speech(client, MODEL, "Exact text.", **option) as stream:
                    assert stream.content_type == ("audio/mpeg" if option else "audio/pcm")
                    assert next(stream.chunks) == b"first"
    assert requests == [{"input": "Exact text.", "model": MODEL, **option} for option in options]
    assert all(b.closed for b in bodies)


@pytest.mark.parametrize(("mime", "wire"), [
    ("audio/mpeg", "mp3"), ("Audio/X-WAV; codecs=1", "wav"), ("audio/vnd.wave", "wav"),
    ("audio/wave", "wav"), ("audio/x-flac", "flac"),
])
def test_chat_recording_part(mime, wire):
    assert speech.chat_audio_part(b"\xff", media_type=mime) == {
        "type": "input_audio", "input_audio": {"format": wire, "data": "/w=="},
    }


@pytest.mark.parametrize(("data", "mime"), [(b"", "audio/wav"), (b"x", "image/png"), (b"x", "audio/")])
def test_invalid_chat_recording(data, mime):
    with pytest.raises(ValueError):
        speech.chat_audio_part(data, media_type=mime)
