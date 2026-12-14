"""Exercise the actual OpenAI request builder against a local transport."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
from openai import APIStatusError, AsyncOpenAI, InternalServerError, OpenAI, RateLimitError

from aion.api import AionDaemonIdentityRequired, AionTranscriptionFileError, model_service_client, speech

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


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
async def test_speech_url_delivery_uses_the_actual_content_type(asynchronous, fallback):
    links = {
        "url": "https://aion.test/v1/audio/speech/media/test-share",
        "unsigned_url": "https://aion.test/v1/audio/speech/recording/content",
        "expires_at": 1900000000, "media_type": "audio/L16;rate=24000",
    }
    requests = []
    replies = []

    def respond(request):
        requests.append(json.loads(request.content))
        assert request.headers["Aion-Usage-Attribution"] == "request-scope"
        if fallback:
            reply = httpx.Response(200, headers={"Content-Type": links["media_type"]},
                                   stream=httpx.ByteStream(b"direct audio"))
        else:
            reply = httpx.Response(200, json={**links, "extra": True},
                                   headers={"Content-Type": "Application/JSON; charset=utf-8"})
        replies.append(reply)
        return reply

    if asynchronous:
        async with async_client(respond) as client:
            async with speech.synthesize_speech_async(client, MODEL, "Hello", output_delivery="url") as result:
                if fallback:
                    assert isinstance(result, speech.AsyncSpeechStream) and not replies[0].is_stream_consumed
                    assert await anext(result.chunks) == b"direct audio"
    else:
        with http_client(respond) as client:
            with speech.synthesize_speech(client, MODEL, "Hello", output_delivery="url") as result:
                if fallback:
                    assert isinstance(result, speech.SpeechStream) and not replies[0].is_stream_consumed
                    assert next(result.chunks) == b"direct audio"
    if fallback:
        assert result.content_type == links["media_type"]
    else:
        assert result == speech.SpeechLinks(**links)
    assert replies[0].is_closed
    assert requests == [{"model": MODEL, "input": "Hello", "output_delivery": "url"}]


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_explicit_speech_stream_preserves_provider_throttling(asynchronous):
    bodies = []

    def handle(request):
        data = json.loads(request.content)
        bodies.append(data)
        if "output_delivery" not in data:
            return httpx.Response(200, headers={"Content-Type": "audio/wav"}, content=b"speech")
        assert data["output_delivery"] == "stream"
        return httpx.Response(429, json={"error": {"code": "speech_provider_429"}})

    if asynchronous:
        async with async_client(handle) as client:
            async with speech.synthesize_speech_async(client, MODEL, "Hello") as audio:
                assert await audio.read() == b"speech"
            with pytest.raises(APIStatusError) as rejected:
                async with speech.synthesize_speech_async(client, MODEL, "Hello", output_delivery="stream"):
                    pytest.fail("A provider rejection yielded audio")
    else:
        with http_client(handle) as client:
            with speech.synthesize_speech(client, MODEL, "Hello") as audio:
                assert audio.read() == b"speech"
            with pytest.raises(APIStatusError) as rejected:
                with speech.synthesize_speech(client, MODEL, "Hello", output_delivery="stream"):
                    pytest.fail("A provider rejection yielded audio")
    assert bodies == [{"model": MODEL, "input": "Hello"}, {"model": MODEL, "input": "Hello", "output_delivery": "stream"}]
    assert (rejected.value.status_code, rejected.value.code) == (429, "speech_provider_429")


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_speech_url_http_failure_is_never_a_link_or_a_second_charge(asynchronous):
    calls = []

    def fail(request):
        calls.append(request)
        return httpx.Response(502, json={"error": {"code": "invalid_speech_result"}})

    with pytest.raises(APIStatusError) as error:
        if asynchronous:
            async with async_client(fail) as client:
                async with speech.synthesize_speech_async(client, MODEL, "Hello", output_delivery="url"):
                    pytest.fail("A rejected synthesis must not yield a result")
        else:
            with http_client(fail) as client:
                with speech.synthesize_speech(client, MODEL, "Hello", output_delivery="url"):
                    pytest.fail("A rejected synthesis must not yield a result")
    assert error.value.code == "invalid_speech_result" and len(calls) == 1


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
    calls = []
    with http_client(lambda request: calls.append(request) or httpx.Response(500)) as client:
        with pytest.raises(InternalServerError):
            speech.transcribe_audio(client, MODEL, file_id="21b14184-971a-420e-85a7-a49f650f35f4")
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
                    if option:
                        assert await stream.read() == b"second"
                        assert await stream.read() == b""
                with pytest.raises(RuntimeError, match="inside"):
                    await stream.read()
    else:
        with http_client(handler) as client:
            for option in options:
                with speech.synthesize_speech(client, MODEL, "Exact text.", **option) as stream:
                    assert stream.content_type == ("audio/mpeg" if option else "audio/pcm")
                    assert next(stream.chunks) == b"first"
                    if option:
                        assert stream.read() == b"second"
                        assert stream.read() == b""
                with pytest.raises(RuntimeError, match="inside"):
                    stream.read()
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
    from aion.core.exceptions import AionFileValidationError
    with pytest.raises(AionFileValidationError):
        speech.chat_audio_part(data, media_type=mime)

@pytest.mark.parametrize("arguments, field", [
    ({"file_id": "invalid"}, "file_id"), ({"version_id": "x"}, "version_id"),
    ({"file_id": "x", "recording": b"x"}, "recording"),
    ({"file_id": "00000000-0000-0000-0000-000000000001", "version_id": "bad"}, "version_id"),
])
async def test_invalid_reference_never_sent(arguments, field):
    from aion.core.exceptions import AionFileValidationError
    async with async_client(lambda req: pytest.fail("sent invalid reference")) as client:
        with pytest.raises(AionFileValidationError, match=field):
            await speech.transcribe_audio_async(client, MODEL, **arguments)


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("status, code, expected", [
    (400, "invalid_request", AionTranscriptionFileError),
    (403, "forbidden", AionTranscriptionFileError),
    (403, "daemon_identity_required", AionDaemonIdentityRequired),
    (404, "file_not_found", AionTranscriptionFileError),
    (410, "file_expired", AionTranscriptionFileError),
    (413, "file_payload_too_large", AionTranscriptionFileError),
    (429, "rate_limit", RateLimitError),
    (500, "internal_error", InternalServerError),
    (503, "unavailable", InternalServerError),
])
async def test_stored_transcription_preserves_the_service_error(asynchronous, status, code, expected):
    file_id, version_id = uuid4(), uuid4()
    requests = []

    def serve(request):
        requests.append(json.loads(request.content))
        details = {"code": code, "message": "detail"}
        if code == "daemon_identity_required":
            details.update(resourceType="deployment", resourceId="example")
        return httpx.Response(status, json={"error": details})

    with pytest.raises(expected) as caught:
        if asynchronous:
            async with async_client(serve) as client:
                await speech.transcribe_audio_async(client, MODEL, file_id=file_id, version_id=version_id)
        else:
            with http_client(serve) as client:
                speech.transcribe_audio(client, MODEL, file_id=file_id, version_id=version_id)

    assert requests == [{"model": MODEL, "fileId": str(file_id), "versionId": str(version_id)}]
    error = caught.value
    if isinstance(error, AionTranscriptionFileError):
        assert (error.file_id, error.version_id) == (str(file_id), str(version_id))
        assert (error.status_code, error.code, error.message) == (status, code, "detail")
        assert isinstance(error.__cause__, APIStatusError)
    elif isinstance(error, AionDaemonIdentityRequired):
        assert (error.resource_type, error.resource_id) == ("deployment", "example")
    else:
        assert error.status_code == status
        assert error.response.json()["error"]["code"] == code


def test_conversation_recording_prefers_exact_reference_and_infers_upload_mime():
    from a2a.types import Part
    from aion.core.a2a.files import ConversationFile, StoredFile
    from aion.core.exceptions import AionFileValidationError

    part = Part(raw=b"clip", filename="voice.mp3", media_type="application/octet-stream")
    file = ConversationFile(part)
    reference = StoredFile(str(uuid4()), str(uuid4()))
    requests = []
    def receive(request):
        requests.append(request)
        return httpx.Response(200, json={"text": "ok"})
    with http_client(receive) as client:
        speech.transcribe_audio(client, MODEL, recording=file)
        stored_part = Part(url="https://aion.test/content", filename="voice.mp3")
        reference.write_to(stored_part)
        stored = ConversationFile(stored_part)
        stored._content = b"already cached"
        speech.transcribe_audio(client, MODEL, recording=stored)
        with pytest.raises(AionFileValidationError, match="Read the recording"):
            speech.transcribe_audio(client, MODEL, recording=ConversationFile(Part(url="https://example.test/a.wav")))
    assert len(requests) == 2
    assert b'filename="voice.mp3"' in requests[0].content and b"audio/mpeg" in requests[0].content
    assert json.loads(requests[1].content) == {"model": MODEL, "fileId": reference.file_id, "versionId": reference.version_id}


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("interrupted", [False, True])
async def test_speech_read_handles_empty_and_interrupted_bodies(asynchronous, interrupted):
    from aion.core.exceptions import AionSpeechStreamClosedError

    class Body(httpx.SyncByteStream, httpx.AsyncByteStream):
        closed = False

        def __iter__(self):
            if interrupted:
                yield b"partial"
                raise httpx.ReadError("interrupted")

        async def __aiter__(self):
            for chunk in self:
                yield chunk

        def close(self):
            self.closed = True

        async def aclose(self):
            self.close()

    body = Body()
    requests = []

    def serve(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "audio/mpeg"}, stream=body)

    if asynchronous:
        async with async_client(serve) as client:
            async with speech.synthesize_speech_async(client, MODEL, "Hello") as stream:
                if interrupted:
                    with pytest.raises(httpx.ReadError, match="interrupted"):
                        await stream.read()
                else:
                    assert await stream.read() == b""
            with pytest.raises(AionSpeechStreamClosedError):
                await stream.read()
    else:
        with http_client(serve) as client:
            with speech.synthesize_speech(client, MODEL, "Hello") as stream:
                if interrupted:
                    with pytest.raises(httpx.ReadError, match="interrupted"):
                        stream.read()
                else:
                    assert stream.read() == b""
            with pytest.raises(AionSpeechStreamClosedError):
                stream.read()
    assert body.closed and len(requests) == 1
