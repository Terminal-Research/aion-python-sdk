"""Exercise Aion video jobs and both media retrieval paths with real sync and async clients."""

import asyncio
import gzip
import json
import logging
from uuid import UUID

import httpx
import pytest
from openai import APIConnectionError, APIStatusError, AsyncOpenAI, OpenAI

from aion.api.model_media import (
    download_model_media, download_model_media_async, open_model_media, open_model_media_async,
)
from aion.api.videos import (
    get_video_status, get_video_status_async, is_video_completed, list_video_models, list_video_models_async,
    submit_video, submit_video_async, video_file_frame, video_file_reference, wait_for_video, wait_for_video_async,
)
from aion.core.exceptions import AionMediaDownloadError, AionMediaStreamClosedError, AionVideoWaitTimeout
from aion.core.runtime.context import AionRuntimeContext, ForwardedAttribution

BASE = "https://api.example.test/mounted/v1"
MODEL = "example/film"
REQUEST = {
    "model": MODEL, "prompt": "Animate these frames.", "generate_audio": False, "seed": 0,
    "frame_images": [
        {"frame_type": "first_frame", "fileId": "e7e2d345-4014-4af3-97b0-062bef994bb3"},
        {"frame_type": "last_frame", "fileId": "8f512ba0-7645-4bc2-bb55-e44596342dd8",
         "versionId": "e25db251-0a81-4860-82ab-5db7900fea65"},
    ],
}


def test_video_file_inputs_preserve_exact_revisions_and_never_fetch_attachments():
    from a2a.types import Part
    from aion.core.a2a.files import ConversationFile, StoredFile
    from aion.core.exceptions import AionFileValidationError

    first, last = REQUEST["frame_images"]
    assert video_file_frame(UUID(first["fileId"]), frame_type="first_frame") == first
    assert video_file_frame(last["fileId"], version_id=UUID(last["versionId"]), frame_type="last_frame") == last
    part = Part(url="https://example.test/photo.png")
    StoredFile(last["fileId"], last["versionId"]).write_to(part)
    stored = ConversationFile(part)
    assert video_file_frame(stored, frame_type="last_frame") == last
    inline = ConversationFile(Part(raw=b"image", filename="input.png"))
    assert video_file_reference(inline) == {"type": "image_url", "image_url": {"url": "data:image/png;base64,aW1hZ2U="}}
    assert video_file_frame(inline, frame_type="first_frame")["frame_type"] == "first_frame"
    for value, revision in [
        ("invalid", None), (first["fileId"], "bad"), (stored, last["versionId"]),
        (ConversationFile(Part(raw=b"voice", media_type="audio/wav")), None),
        (ConversationFile(Part(url="https://example.test/image", media_type="image/png")), None),
    ]:
        with pytest.raises(AionFileValidationError):
            video_file_reference(value, version_id=revision)


def model_client(asynchronous, handler):
    transport = httpx.MockTransport(handler)
    if asynchronous:
        return AsyncOpenAI(base_url=BASE, api_key="reader", http_client=httpx.AsyncClient(transport=transport, follow_redirects=True))
    return OpenAI(base_url=BASE, api_key="reader", http_client=httpx.Client(transport=transport, follow_redirects=True))


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_active_video_progress(asynchronous):
    url = BASE + "/videos/active"
    for state, detail, progress in [("pending", "submitting", 0), ("in_progress", "generating", 37.5)]:
        payload = {"id": "active", "polling_url": url, "status": state, "status_detail": detail, "progress": progress}
        client = model_client(asynchronous, lambda _: httpx.Response(200, json=payload))
        if asynchronous:
            async with client:
                assert await get_video_status_async(client, url) == payload
        else:
            with client:
                assert get_video_status(client, url) == payload


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_independent_submissions_and_attributed_reads(monkeypatch, asynchronous):
    carrier = "submitting-turn"
    monkeypatch.setattr(
        "aion.api.callback_attribution.get_aion_runtime_context",
        lambda: AionRuntimeContext(callback_attribution=ForwardedAttribution(carrier)),
    )
    model = {"id": MODEL, "prices": [{"billable": "duration", "unit": "second", "credits": 0.12}]}
    posts = []
    poll_url = BASE + "/videos/first"
    protected = poll_url + "/content?index=1"
    completed = {"id": "first", "status": "completed", "polling_url": poll_url, "unsigned_urls": [protected]}

    def handle(request):
        assert request.headers["Authorization"] == "Bearer reader"
        assert request.headers["Aion-Usage-Attribution"] == carrier
        if request.method == "POST":
            assert str(request.url) == BASE + "/videos"
            assert json.loads(request.content) == REQUEST
            assert "Idempotency-Key" not in request.headers
            job_id = ["first", "second"][len(posts)]
            posts.append(job_id)
            return httpx.Response(202, json={"id": job_id, "status": "pending", "polling_url": BASE + "/videos/" + job_id})
        if str(request.url) == BASE + "/videos/models":
            return httpx.Response(200, json={"data": [model]})
        if str(request.url) == poll_url:
            return httpx.Response(200, json=completed)
        assert str(request.url) == protected
        return httpx.Response(200, headers={"Content-Type": "video/mp4"}, stream=httpx.ByteStream(b"video"))

    if asynchronous:
        async with model_client(True, handle) as client:
            assert await list_video_models_async(client) == [model]
            receipt = await submit_video_async(client, REQUEST)
            assert (await submit_video_async(client, REQUEST))["id"] != receipt["id"]
            carrier = "reading-turn"
            job = await get_video_status_async(client, receipt["polling_url"])
            assert job == completed
            async with download_model_media_async(job["unsigned_urls"][0], client=client) as response:
                assert not response.is_stream_consumed
                assert await anext(response.aiter_bytes()) == b"video"
            assert response.is_closed and not client.is_closed()
    else:
        with model_client(False, handle) as client:
            assert list_video_models(client) == [model]
            receipt = submit_video(client, REQUEST)
            assert submit_video(client, REQUEST)["id"] != receipt["id"]
            carrier = "reading-turn"
            job = get_video_status(client, receipt["polling_url"])
            assert job == completed
            with download_model_media(job["unsigned_urls"][0], client=client) as response:
                assert not response.is_stream_consumed
                assert next(response.iter_bytes()) == b"video"
            assert response.is_closed and not client.is_closed()
    assert is_video_completed(job)
    assert job["unsigned_urls"] == [protected]
    assert not is_video_completed(receipt)
    assert posts == ["first", "second"]


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("failure", ["ambiguous", "disconnected", "redirect"])
async def test_paid_submit_never_replays(asynchronous, failure):
    attempts = []

    def handle(request):
        attempts.append(request)
        if failure == "disconnected":
            raise httpx.ReadError("disconnected", request=request)
        if failure == "redirect":
            return httpx.Response(307, headers={"Location": BASE + "/second"})
        return httpx.Response(502, json={"error": {"code": "submission_outcome_unknown"}})

    with pytest.raises((APIConnectionError, APIStatusError)) as caught:
        if asynchronous:
            async with model_client(True, handle) as client:
                await submit_video_async(client, REQUEST)
        else:
            with model_client(False, handle) as client:
                submit_video(client, REQUEST)
    if failure == "ambiguous":
        assert caught.value.code == "submission_outcome_unknown"
    assert len(attempts) == 1


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_terminal_job_is_data_but_an_expired_download_is_an_error(asynchronous):
    url = BASE + "/videos/result"
    failed = {"id": "result", "polling_url": url, "status": "failed", "error_code": "provider_failed"}

    def handle(request):
        if str(request.url) == url:
            return httpx.Response(200, json=failed)
        return httpx.Response(410, json={"error": {"code": "output_gone"}})

    if asynchronous:
        async with model_client(True, handle) as client:
            assert await get_video_status_async(client, url) == failed
            with pytest.raises(APIStatusError) as error:
                async with download_model_media_async(url + "/content", client=client):
                    pytest.fail("An expired download must fail before yielding a stream")
    else:
        with model_client(False, handle) as client:
            assert get_video_status(client, url) == failed
            with pytest.raises(APIStatusError) as error:
                with download_model_media(url + "/content", client=client):
                    pytest.fail("An expired download must fail before yielding a stream")
    assert error.value.status_code == 410 and error.value.code == "output_gone"


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_protected_reads_reject_foreign_origin_before_sending(asynchronous):
    foreign = "https://elsewhere.example/v1/videos/result"
    def unexpected(request):
        pytest.fail("Credentials left the configured Aion origin")

    if asynchronous:
        async with model_client(True, unexpected) as client:
            with pytest.raises(ValueError, match="origin"):
                await get_video_status_async(client, foreign)
            with pytest.raises(ValueError, match="origin"):
                async with download_model_media_async(foreign, client=client):
                    pass
    else:
        with model_client(False, unexpected) as client:
            with pytest.raises(ValueError, match="origin"):
                get_video_status(client, foreign)
            with pytest.raises(ValueError, match="origin"):
                with download_model_media(foreign, client=client):
                    pass


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("path", ["/videos/media/share", "/audio/speech/media/share"])
@pytest.mark.parametrize("timeout", [None, httpx.Timeout(1.0, read=0.25)])
async def test_signed_download_needs_no_aion_credentials(monkeypatch, asynchronous, path, timeout):
    url = BASE + path
    monkeypatch.setattr(
        "aion.api.callback_attribution.get_aion_runtime_context",
        lambda: pytest.fail("A public download attempted to resolve Aion attribution"),
    )

    def handle(_transport, request):
        assert str(request.url) == url
        assert request.extensions["timeout"]["read"] == (30.0 if timeout is None else 0.25)
        assert "Authorization" not in request.headers and "Aion-Usage-Attribution" not in request.headers
        return httpx.Response(200, stream=httpx.ByteStream(b"shared media"))

    async def handle_async(transport, request):
        return handle(transport, request)

    if asynchronous:
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async)
        async with download_model_media_async(url, timeout=timeout) as response:
            assert not response.is_stream_consumed
            assert await anext(response.aiter_bytes()) == b"shared media"
    else:
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
        with download_model_media(url, timeout=timeout) as response:
            assert not response.is_stream_consumed
            assert next(response.iter_bytes()) == b"shared media"
    assert response.is_closed


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_protected_timeout_applies_to_one_download(asynchronous):
    timeouts = []

    def reply(request):
        timeouts.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, content=b"media")

    url = BASE + "/videos/result/content"
    if asynchronous:
        async with model_client(True, reply) as client:
            default = client.timeout.read
            for timeout in (0.25, None):
                async with download_model_media_async(url, client=client, timeout=timeout):
                    pass
    else:
        with model_client(False, reply) as client:
            default = client.timeout.read
            for timeout in (0.25, None):
                with download_model_media(url, client=client, timeout=timeout):
                    pass
    assert timeouts == [0.25, default]


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("status", [307, 503])
@pytest.mark.parametrize("preformatted", [False, True])
async def test_signed_download_diagnostics_omit_bearer_urls(monkeypatch, caplog, asynchronous, status, preformatted):
    share = "fixture-share-marker"
    destination = "fixture-location-marker"
    url = f"{BASE}/videos/media/{share}"

    def reply(_transport, request):
        assert str(request.url) == url
        headers = {"Retry-After": "3"}
        if status == 307:
            headers["Location"] = f"{BASE}/media/{destination}"
        return httpx.Response(status, headers=headers, json={"error": {"code": "media_unavailable"}})

    async def async_reply(transport, request):
        return reply(transport, request)

    if preformatted:
        def format_first(record):
            record.msg = record.getMessage()
            record.args = None
            return True

        logger = logging.getLogger("httpx")
        monkeypatch.setattr(logger, "filters", [format_first, *logger.filters])
    caplog.set_level(logging.INFO, logger="httpx")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reply)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_reply)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        if asynchronous:
            async with download_model_media_async(url):
                pytest.fail("A rejected download yielded a stream")
        else:
            with download_model_media(url):
                pytest.fail("A rejected download yielded a stream")
    assert caught.value.response.status_code == status
    assert caught.value.response.headers["Retry-After"] == "3"
    assert "[signed media URL]" in caplog.text
    for marker in (share, destination):
        assert marker not in str(caught.value)
        assert marker not in repr(caught.value.request)
        assert marker not in caplog.text

    # Other requests keep the normal HTTPX diagnostic.
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as ordinary:
        ordinary.get(BASE + "/videos/models")
    assert BASE + "/videos/models" in caplog.text


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("oversized", [False, True])
async def test_signed_error_body_is_bounded_and_readable_after_close(monkeypatch, asynchronous, oversized):
    envelope = {"error": {"code": "output_not_ready", "message": "Still publishing."}}
    first = b"x" * (64 * 1024 + 1) if oversized else json.dumps(envelope).encode()

    class Body(httpx.SyncByteStream, httpx.AsyncByteStream):
        def __iter__(self):
            yield gzip.compress(first)
            if oversized:
                pytest.fail("Read past the signed error limit")

        async def __aiter__(self):
            for chunk in self:
                yield chunk

    upstream = httpx.Response(409, headers={"Content-Encoding": "gzip", "Retry-After": "3"}, stream=Body())
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda *args: upstream)

    async def reply(*args):
        return upstream

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reply)
    url = BASE + "/videos/media/share"
    with pytest.raises(httpx.HTTPStatusError) as caught:
        if asynchronous:
            async with download_model_media_async(url):
                pytest.fail("A conflict yielded media")
        else:
            with download_model_media(url):
                pytest.fail("A conflict yielded media")
    assert upstream.is_closed
    response = caught.value.response
    assert response.status_code == 409 and response.headers["Retry-After"] == "3"
    if oversized:
        assert response.content == b""
    else:
        assert response.json() == envelope


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("code", ["job_has_no_output", "job_not_ready", "output_not_ready"])
async def test_protected_conflict_returns_the_first_aion_code(asynchronous, code):
    attempts = []

    def reply(request):
        attempts.append(request)
        return httpx.Response(409, json={"error": {"code": code}})

    url = BASE + "/videos/job/content"
    with pytest.raises(APIStatusError) as caught:
        if asynchronous:
            async with model_client(True, reply) as client, download_model_media_async(url, client=client):
                pytest.fail("A conflict yielded media")
        else:
            with model_client(False, reply) as client, download_model_media(url, client=client):
                pytest.fail("A conflict yielded media")
    assert caught.value.code == code
    assert len(attempts) == 1


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("terminal", ["completed", "failed", "expired", "cancelled"])
async def test_resume_by_receipt_and_wait_for_terminal_status(asynchronous, terminal):
    url = BASE + "/videos/wait"
    job = {"polling_url": url, "id": "wait", "status": "pending"}
    result = {**job, "status": terminal, "usage": {"cost": 0.02}}
    if terminal == "completed":
        result["unsigned_urls"] = [url + "/content?index=0"]
    else:
        result["error_code"] = "provider_" + terminal
    calls = []

    def handle(request):
        assert request.method == "GET" and str(request.url) == url
        calls.append(request)
        return httpx.Response(200, json=job if len(calls) < 3 else result)

    if asynchronous:
        async with model_client(True, handle) as client:
            assert await get_video_status_async(client, polling_url=job) == job
            with pytest.raises(ValueError):
                await wait_for_video_async(client, "https://elsewhere.test/videos/x")
            assert await wait_for_video_async(client, job, poll_interval=0.001) == result
    else:
        with model_client(False, handle) as client:
            assert get_video_status(client, polling_url=job) == job
            with pytest.raises(ValueError):
                wait_for_video(client, "https://elsewhere.test/videos/x")
            assert wait_for_video(client, job, poll_interval=0.001) == result
    assert len(calls) == 3


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_wait_timeout_returns_resumable_url_and_never_submits(asynchronous):
    url = BASE + "/videos/slow"
    calls = []

    def handle(request):
        calls.append(request.method)
        state = "pending" if len(calls) == 1 else "failed"
        return httpx.Response(200, json={"status": state, "polling_url": url, "id": "slow"})

    if asynchronous:
        async with model_client(True, handle) as client:
            with pytest.raises(AionVideoWaitTimeout) as caught:
                await wait_for_video_async(client, url, timeout=0.05)
            result = await wait_for_video_async(client, caught.value.polling_url)
    else:
        with model_client(False, handle) as client:
            with pytest.raises(AionVideoWaitTimeout) as caught:
                wait_for_video(client, url, timeout=0.05)
            result = wait_for_video(client, caught.value.polling_url)
    assert result["status"] == "failed"
    assert calls == ["GET", "GET"]


async def test_cancelling_async_wait_stops_an_inflight_read():
    entered = asyncio.Event()

    async def slow(request):
        entered.set()
        await asyncio.Future()

    async with model_client(True, slow) as client:
        task = asyncio.create_task(wait_for_video_async(client, BASE + "/videos/resume"))
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(AionVideoWaitTimeout):
            await wait_for_video_async(client, BASE + "/videos/resume", timeout=0.05)


def test_slow_sync_status_reads_respect_both_deadlines():
    import time

    def slow(request):
        budget = request.extensions["timeout"]
        assert budget["connect"] == 0.001
        assert 0 < budget["read"] <= 0.05
        time.sleep(0.06)
        raise httpx.ReadTimeout("slow", request=request)

    url = BASE + "/videos/slow"
    with model_client(False, slow) as client:
        client.timeout = httpx.Timeout(10, connect=0.001)
        with pytest.raises(AionVideoWaitTimeout) as caught:
            wait_for_video(client, url, timeout=0.05)
        assert caught.value.polling_url == url


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize("status,code", [
    (409, "job_not_ready"), (409, "output_not_ready"), (409, "job_has_no_output"),
    (410, "output_gone"), (429, "rate_limited"), (503, "media_unavailable"),
])
async def test_media_stream_http_errors(monkeypatch, asynchronous, protected, status, code):
    url = BASE + ("/videos/job/content" if protected else "/videos/media/private-marker")
    attempts = []

    def handle(request):
        attempts.append(request.method)
        assert ("authorization" in request.headers) == protected
        return httpx.Response(status, headers={"Retry-After": "3"}, json={"error": {"message": "Read failed", "code": code}})

    async def reply(_transport, request):
        return handle(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, request: handle(request))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reply)
    with pytest.raises(AionMediaDownloadError) as caught:
        if asynchronous:
            async with model_client(True, handle) as client:
                async with open_model_media_async(url, client=client if protected else None):
                    pytest.fail("Unexpected stream")
        else:
            with model_client(False, handle) as client:
                with open_model_media(url, client=client if protected else None):
                    pytest.fail("Unexpected stream")
    error = caught.value
    assert (error.status_code, error.code, error.message, error.retry_after) == (status, code, "Read failed", "3")
    assert "private-marker" not in str(error)
    assert attempts == ["GET"]


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("consume", [False, True])
@pytest.mark.parametrize("protected", [False, True])
async def test_model_stream_closes_on_partial_read(monkeypatch, asynchronous, consume, protected):
    class Chunks(httpx.SyncByteStream, httpx.AsyncByteStream):
        def __iter__(self):
            yield b"start"
            yield b"end"

        async def __aiter__(self):
            for value in self:
                yield value

    response = httpx.Response(200, stream=Chunks(), headers={"content-type": "audio/wav"})
    url = BASE + ("/audio/speech/clip/content" if protected else "/audio/speech/media/share")
    requests = []

    def handle(request):
        requests.append(request)
        return response

    async def reply(_transport, request):
        return handle(request)

    if not protected:
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, request: handle(request))
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reply)

    if asynchronous:
        async with model_client(True, handle) as client:
            async with open_model_media_async(url, client=client if protected else None, timeout=0.25) as stream:
                assert stream.content_type == "audio/wav"
                assert await anext(stream.chunks) == b"start"
                if consume:
                    assert await stream.read() == b"end"
            assert response.is_closed and not client.is_closed()
            with pytest.raises(AionMediaStreamClosedError):
                await stream.read()
    else:
        with model_client(False, handle) as client:
            with open_model_media(url, client=client if protected else None, timeout=0.25) as stream:
                assert stream.content_type == "audio/wav"
                assert next(stream.chunks) == b"start"
                if consume:
                    assert stream.read() == b"end"
            assert response.is_closed and not client.is_closed()
            with pytest.raises(AionMediaStreamClosedError):
                stream.read()
    assert len(requests) == 1
    assert ("authorization" in requests[0].headers) == protected
    assert requests[0].extensions["timeout"]["read"] == 0.25
