"""Who may read a stored file of a shared conversation: its owner, not every participant.

The participants of a shared context share the conversation, so one
participant's turn sees the files another sent. The storage service grants a
link to a stored file only on behalf of its owner, the usage attribution it
was stored under. Here the turn's conversation, ``StoredFileLinks`` and the
upload manager are the real ones; the storage backend grants links to the
owner only, and the download of an address is recorded instead of made.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Iterator, Optional
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from a2a.types import Message, Part, Role, Task, TaskState, TaskStatus

import aion.core.runtime.context.conversation as conversation_module
from aion.api.file_service_client import AionFileClient
from aion.api.http import AionRefreshingJWTManager
from aion.core.constants import AION_USAGE_ATTRIBUTION_HEADER
from aion.core.settings import api_settings
from aion.core.a2a.files import StoredFile, files_of
from aion.core.agent.model_files import ModelFileForbiddenError, ModelFileRemovedError, read_file_for_model
from aion.core.agent.testing import use_conversation
from aion.core.exceptions import (
    AionCredentialsRejectedError,
    AionTokenUnavailableError,
    ConversationFileError,
    ConversationFileForbiddenError,
    ConversationFileRemovedError,
    ConversationFileTooLargeError,
    ConversationFileUnavailableError,
    TaskFailedError,
)
from aion.core.http import file_transport
from aion.core.runtime.context import ForwardedAttribution, get_aion_runtime_context
from aion.core.runtime.context.registry import AionRuntimeContextRegistry
from aion.server.files import links as links_module
from aion.server.files.links import StoredFileLinks
from aion.server.files.storage import (
    FileStorageBackend,
    FileUploadErrorCode,
    FileUploadManager,
    UploadContext,
    UploadFailure,
    UploadReceipt,
)
from aion.server.tasks.conversation import _StoredConversation
from aion.server.files.storage.backends.aion import AionFileStorageBackend
from tests.unit.support.settings import use_api_http_url

NOW = datetime(2026, 11, 17, 12, tzinfo=timezone.utc)
ADDRESS = "https://files.test/files/file-1/versions/version-1/content"
OWNER, OTHER = "carrier-alice", "carrier-bob"
CONTENT = b"%PDF-1.7 alice's report"


class _OwnerOnly(FileStorageBackend):
    """Grants a link to the file's owner only, on behalf of the attribution the turn runs under, as Aion Files does."""

    def __init__(self) -> None:
        self.asked_by: list[Optional[str]] = []
        self.failure: Optional[UploadFailure] = None
        self.delay = 0.0

    async def store_many(self, uploads, *, context):
        raise AssertionError("nothing is uploaded here")

    async def renew_link(self, file_id, version_id, *, context=None):
        runtime = get_aion_runtime_context()
        attribution = runtime.get_callback_attribution() if runtime is not None else None
        carrier = attribution.carrier if attribution is not None else None
        self.asked_by.append(carrier)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.failure is not None:
            return self.failure
        if carrier != OWNER:
            return UploadFailure(FileUploadErrorCode.STORAGE_FORBIDDEN)
        return UploadReceipt(
            uri=ADDRESS,
            link=f"https://files.test/content?grant=for-{carrier}",
            file_id=file_id,
            version_id=version_id,
            access_expires_at=(NOW + timedelta(hours=1)).isoformat(),
        )


class _Runs:
    """The context's runs: one task of the owner's, whose message carries the stored file."""

    def __init__(self, part: Part) -> None:
        self._task = Task(
            id="alices-task",
            context_id="shared",
            status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
            history=[Message(message_id="m-1", role=Role.ROLE_USER, parts=[part])],
        )

    async def holds(self, context_id, holder) -> bool:
        return True

    async def tasks(self, context_id, *, states=None, limit=None) -> list[Task]:
        return [self._task]


def _stored_part() -> Part:
    """A part as the Aion backend stores it: the version's protected address, and the file it names."""
    part = Part(url=ADDRESS, filename="a.pdf", media_type="application/pdf")
    StoredFile.create("file-1", "version-1", retention_expires_at=NOW + timedelta(days=30)).write_to(part)
    return part


@pytest.fixture
def backend() -> _OwnerOnly:
    return _OwnerOnly()


@pytest.fixture
def links(backend) -> StoredFileLinks:
    return StoredFileLinks(FileUploadManager(backend), now=lambda: NOW)


@pytest.fixture
def conversation(links) -> _StoredConversation:
    return _StoredConversation(
        None, _Runs(_stored_part()), None, context_id="shared", task_id="bobs-task", holder=object(), file_links=links
    )


@pytest.fixture
def fetched(monkeypatch) -> list[str]:
    """The addresses downloaded: a link answers with the file, the protected address refuses a request without one."""
    downloads: list[str] = []

    async def fetch(url: str, *, label: str, max_bytes=None) -> bytes:
        downloads.append(url)
        if "grant=" in url:
            return CONTENT
        raise ConversationFileError(
            f"File {label!r} could not be read: its address answered HTTP 401. The address refused access.",
            status_code=401,
        )

    monkeypatch.setattr(conversation_module, "fetch_file", fetch)
    return downloads


@contextmanager
def turn_of(carrier: str, conversation: _StoredConversation) -> Iterator[None]:
    """Run the block as the turn of the participant whose usage attribution is ``carrier``."""
    with use_conversation(conversation):
        current = AionRuntimeContextRegistry.get_current_context()
        AionRuntimeContextRegistry.set_current_context(
            current.replace(callback_attribution=ForwardedAttribution(carrier))
        )
        yield


@pytest.mark.parametrize("annotated", [False, True])
@pytest.mark.parametrize("status,expected", [
    (200, None), (401, ConversationFileForbiddenError), (403, ConversationFileForbiddenError),
    (410, ConversationFileRemovedError),
    (503, ConversationFileUnavailableError), (302, ConversationFileError),
])
async def test_protected_read_uses_only_the_attributed_get(annotated, status, expected):
    seen = []

    async def handle(request):
        seen.append(request)
        return httpx.Response(status, content=CONTENT, headers={"Location": "https://other.test/secret"})

    class Token:
        async def get_token(self):
            return "version-token"

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=True) as http:
        client = AionFileClient(jwt_manager=Token(), base_url="https://files.test", http_client=http)
        manager = FileUploadManager(AionFileStorageBackend(client))
        part = _stored_part() if annotated else Part(url=ADDRESS, filename="a.pdf")
        conversation = _StoredConversation(None, _Runs(part), None, context_id="shared", task_id="nested",
                                           holder=object(), storage=manager, file_links=StoredFileLinks(manager))
        with turn_of(OTHER, conversation):
            if expected:
                with pytest.raises(expected):
                    await conversation.read_file(part)
            else:
                assert await conversation.read_file(part) == CONTENT
                assert await conversation.read_file(part) == CONTENT
    assert [(r.method, str(r.url)) for r in seen] == [("GET", ADDRESS)]
    assert seen[0].headers["Authorization"] == "Bearer version-token"
    assert seen[0].headers[AION_USAGE_ATTRIBUTION_HEADER] == OTHER


@pytest.fixture
def tokens(monkeypatch):
    monkeypatch.setattr(api_settings, "client_id", "test-client")
    monkeypatch.setattr(api_settings, "client_secret", "test-secret")
    return AionRefreshingJWTManager()


@pytest.mark.parametrize("file_status", [200, 403])
async def test_model_file_read_retries_token_outage_before_checking_access(tokens, monkeypatch, file_status):
    bearer = jwt.encode({"exp": datetime.now(timezone.utc) + timedelta(hours=1)}, "secret", algorithm="HS256")
    issue = AsyncMock(side_effect=[httpx.Response(503), httpx.Response(200, json={"accessToken": bearer})])
    monkeypatch.setattr(tokens._client, "request", issue)
    reads = []

    def download(request):
        reads.append(request)
        return httpx.Response(file_status, content=CONTENT)

    async with httpx.AsyncClient(transport=httpx.MockTransport(download)) as http:
        files = AionFileClient(jwt_manager=tokens, base_url="https://files.test", http_client=http)
        storage = FileUploadManager(AionFileStorageBackend(files))
        conversation = _StoredConversation(None, _Runs(_stored_part()), None, context_id="shared", task_id="nested",
                                           holder=object(), storage=storage, file_links=StoredFileLinks(storage))
        with turn_of(OTHER, conversation):
            with pytest.raises(TaskFailedError, match="Try again later") as failure:
                await read_file_for_model(ADDRESS, name="a.pdf")
            unavailable = failure.value.__cause__
            assert isinstance(unavailable, ConversationFileUnavailableError)
            assert isinstance(unavailable.__cause__, AionTokenUnavailableError)
            assert unavailable.__cause__.status_code == 503
            assert not reads

            if file_status == 403:
                with pytest.raises(ModelFileForbiddenError):
                    await read_file_for_model(ADDRESS, name="a.pdf")
            else:
                assert await read_file_for_model(ADDRESS, name="a.pdf") == CONTENT

    assert [call.kwargs["endpoint"] for call in issue.await_args_list] == ["/auth/tokens"] * 2
    assert [(r.method, str(r.url)) for r in reads] == [("GET", ADDRESS)]
    assert reads[0].headers[AION_USAGE_ATTRIBUTION_HEADER] == OTHER


async def test_issuer_401_surfaces_agent_credentials_error_before_files(tokens, monkeypatch):
    issue = AsyncMock(return_value=httpx.Response(401))
    monkeypatch.setattr(tokens._client, "request", issue)
    download = AsyncMock(return_value=httpx.Response(200, content=CONTENT))
    async with httpx.AsyncClient(transport=httpx.MockTransport(download)) as http:
        files = AionFileClient(jwt_manager=tokens, base_url="https://files.test", http_client=http)
        with pytest.raises(ConversationFileError, match="rejected the agent's client credentials") as failure:
            await files.read_content(ADDRESS)
        assert not isinstance(failure.value, ConversationFileForbiddenError)
        assert isinstance(failure.value.__cause__, AionCredentialsRejectedError)
        issue.assert_awaited_once()
        download.assert_not_awaited()


async def test_direct_read_accepts_empty_content_limits_bytes_and_confines_credentials():
    seen = []
    bodies = iter([b"", b"over-limit"])

    async def handle(request):
        seen.append(request)
        return httpx.Response(200, content=next(bodies))

    class Token:
        async def get_token(self):
            return "version-token"

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = AionFileClient(jwt_manager=Token(), base_url="https://files.test", http_client=http)
        current = client.content_url("file-1")
        for other in (ADDRESS + "?grant=explicit", ADDRESS + "#fragment", ADDRESS.replace("files.test", "evil.test"),
                      ADDRESS.replace("file-1", ".."), ADDRESS.replace("file-1", "%2F"),
                      current + "?grant=explicit", current.replace("files.test", "files.test.example")):
            assert await client.read_content(other) is None
        assert await client.read_content(current, max_bytes=0) == b""
        with pytest.raises(ConversationFileTooLargeError):
            await client.read_content(ADDRESS, max_bytes=1)
    assert len(seen) == 2
    assert all(AION_USAGE_ATTRIBUTION_HEADER not in r.headers for r in seen)


@pytest.mark.parametrize("address", [ADDRESS, "https://files.test/files/file-1/content"])
async def test_turn_without_an_upload_backend_reads_the_configured_service(monkeypatch, address):
    seen = []

    async def handle(request):
        seen.append((request.method, str(request.url)))
        assert request.headers[AION_USAGE_ATTRIBUTION_HEADER] == OTHER
        return httpx.Response(200, content=CONTENT)

    class Token:
        async def get_token(self):
            return "version-token"

    use_api_http_url(monkeypatch, "https://files.test")
    monkeypatch.setattr(api_settings, "client_id", "test-client")
    monkeypatch.setattr(api_settings, "client_secret", "test-secret")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = AionFileClient(jwt_manager=Token(), http_client=http)
        monkeypatch.setattr("aion.server.tasks.conversation.AionFileClient", lambda: client)
        conversation = _StoredConversation(None, None, None, context_id="shared", task_id="nested", holder=None)
        with turn_of(OTHER, conversation):
            assert await conversation.read_file(Part(url=address)) == CONTENT
    assert seen == [("GET", address)]


@pytest.mark.parametrize("status", [200, 403, 410], ids=["available", "denied", "expired"])
async def test_explicit_bearer_links_use_the_supplied_grant_once(status, conversation, backend, monkeypatch):
    part = _stored_part()
    part.url += "?grant=supplied"
    seen = []

    async def download(request):
        seen.append((request.method, str(request.url)))
        assert "Authorization" not in request.headers
        assert AION_USAGE_ATTRIBUTION_HEADER not in request.headers
        return httpx.Response(status, content=CONTENT)

    use_api_http_url(monkeypatch, "https://files.test")
    monkeypatch.setattr(file_transport, "async_file_transport", lambda: httpx.MockTransport(download))
    with turn_of(OTHER, conversation):
        if status == 200:
            assert await conversation.read_file(part) == CONTENT
        else:
            with pytest.raises(ConversationFileError) as denied:
                await conversation.read_file(part)
            assert denied.value.status_code == status
    assert seen == [("GET", part.url)]
    assert backend.asked_by == []


class TestAnotherParticipantsFile:
    NOT_AVAILABLE = "File 'a.pdf' (application/pdf) is not available to this sender."

    async def test_it_is_neither_read_nor_linked(self, conversation, backend, fetched) -> None:
        part = _stored_part()
        file = files_of(Message(message_id="m-1", role=Role.ROLE_USER, parts=[part]))[0]

        with turn_of(OTHER, conversation):
            reads = [
                file.read(),
                file.link(),
                conversation.read_file(part),
                conversation.read_file_at(ADDRESS),
                conversation.file_link(part),
            ]
            for read in reads:
                with pytest.raises(ConversationFileForbiddenError) as refused:
                    await read
                assert str(refused.value) == self.NOT_AVAILABLE

        assert fetched == []
        # Asked once: the refusal is remembered for the participant's attribution.
        assert backend.asked_by == [OTHER]

    async def test_the_model_helper_reports_it_as_left_out(self, conversation, fetched) -> None:
        with turn_of(OTHER, conversation):
            with pytest.raises(ModelFileForbiddenError):
                await read_file_for_model(ADDRESS, name="a.pdf", stored=StoredFile.of(_stored_part()))
            with pytest.raises(ModelFileForbiddenError):
                await read_file_for_model(ADDRESS, name="a.pdf")

        assert fetched == []

    async def test_the_owner_still_reads_it(self, conversation, backend, fetched) -> None:
        part = _stored_part()
        with turn_of(OTHER, conversation), pytest.raises(ConversationFileForbiddenError):
            await conversation.read_file(part)

        with turn_of(OWNER, conversation):
            assert await files_of(Message(message_id="m-1", parts=[part]))[0].read() == CONTENT
            assert await conversation.file_link(part) == f"https://files.test/content?grant=for-{OWNER}"

        assert fetched == [f"https://files.test/content?grant=for-{OWNER}"]
        assert backend.asked_by == [OTHER, OWNER]

    async def test_an_answer_to_the_participant_keeps_the_address(self, conversation, links, fetched) -> None:
        """What leaves the server for a participant the file is refused to keeps the protected address."""
        part = _stored_part()
        with turn_of(OTHER, conversation), pytest.raises(ConversationFileForbiddenError):
            await conversation.file_link(part)

        message = Message(message_id="m-1", role=Role.ROLE_USER, parts=[part])
        answered = await links.refresh(message, context=UploadContext(usage_attribution=OTHER))

        assert answered is message
        assert answered.parts[0].url == ADDRESS


class TestAFailureThatIsNoRefusal:
    """A link not issued for a lasting reason other than a refusal leaves the read as it is: through the part's address."""

    async def test_the_read_goes_to_the_address_and_fails(self, conversation, backend, fetched) -> None:
        backend.failure = UploadFailure(FileUploadErrorCode.NO_DAEMON_IDENTITY)

        with turn_of(OTHER, conversation):
            with pytest.raises(ConversationFileError) as failed:
                await conversation.read_file(_stored_part())
            with pytest.raises(TaskFailedError) as model_failed:
                await read_file_for_model(ADDRESS, name="a.pdf", stored=StoredFile.of(_stored_part()))

        assert not isinstance(failed.value, ConversationFileForbiddenError)
        assert failed.value.status_code == 401
        assert not isinstance(model_failed.value, ModelFileForbiddenError)
        assert fetched == [ADDRESS, ADDRESS]


class TestAFailureThatMayPass:
    """The storage service down for a moment: the owner's read fails with that reason, and works once it is back.

    The read does not go to the protected address, which would refuse it, and
    the SDK's models fail the turn with the reason instead of leaving out a
    file the sender sent.
    """

    UNAVAILABLE = (
        "File 'a.pdf' (application/pdf) cannot be read now: no download link could be issued for it. Try again later."
    )

    @staticmethod
    def _reads(conversation: _StoredConversation) -> list:
        part = _stored_part()
        file = files_of(Message(message_id="m-1", role=Role.ROLE_USER, parts=[part]))[0]
        return [
            file.read(),
            file.link(),
            conversation.read_file(part),
            conversation.read_file_at(ADDRESS),
            conversation.file_link(part),
        ]

    async def test_the_owners_read_fails_with_the_reason(self, conversation, backend, fetched) -> None:
        backend.failure = UploadFailure(FileUploadErrorCode.STORAGE_UNAVAILABLE, retryable=True)

        with turn_of(OWNER, conversation):
            for read in self._reads(conversation):
                with pytest.raises(ConversationFileUnavailableError) as unavailable:
                    await read
                assert str(unavailable.value) == self.UNAVAILABLE
            with pytest.raises(TaskFailedError) as model_failed:
                await read_file_for_model(ADDRESS, name="a.pdf", stored=StoredFile.of(_stored_part()))

        assert str(model_failed.value) == (
            "File 'a.pdf' cannot be read now: no download link could be issued for it. Try again later. "
            "It could not be sent to the model."
        )
        assert fetched == []
        # Asked once: the failure answers the reads that follow it for a few seconds.
        assert backend.asked_by == [OWNER]

    async def test_a_link_that_does_not_come_in_time(self, conversation, backend, fetched, monkeypatch) -> None:
        monkeypatch.setattr(links_module, "RENEWAL_TIMEOUT_SECONDS", 0.05)
        backend.delay = 5

        with turn_of(OWNER, conversation), pytest.raises(ConversationFileUnavailableError):
            await asyncio.wait_for(conversation.read_file(_stored_part()), timeout=1)

        assert fetched == []

    async def test_the_owner_reads_it_once_the_storage_is_back(self, conversation, backend, fetched, monkeypatch) -> None:
        backend.failure = UploadFailure(FileUploadErrorCode.STORAGE_UNAVAILABLE, retryable=True)
        with turn_of(OWNER, conversation), pytest.raises(ConversationFileUnavailableError):
            await conversation.read_file(_stored_part())

        monkeypatch.setattr(links_module, "RETRY_UNAVAILABLE_AFTER_SECONDS", 0.0)
        backend.failure = None
        with turn_of(OWNER, conversation):
            assert await conversation.read_file(_stored_part()) == CONTENT

        assert fetched == [f"https://files.test/content?grant=for-{OWNER}"]


class TestARemovedFile:
    """A file no longer stored reads as removed for every participant, its owner included, and is never fetched.

    The SDK stores a conversation's files for 30 days from their upload; the
    message with the file stays in the history every later turn reads.
    """

    REMOVED = "File 'a.pdf' (application/pdf) is no longer available."

    @staticmethod
    def _conversation(links: StoredFileLinks) -> _StoredConversation:
        return _StoredConversation(
            None, _Runs(_stored_part()), None, context_id="shared", task_id="bobs-task", holder=object(), file_links=links
        )

    def _reads(self, conversation: _StoredConversation) -> list:
        part = _stored_part()
        file = files_of(Message(message_id="m-1", role=Role.ROLE_USER, parts=[part]))[0]
        return [
            file.read(),
            file.link(),
            conversation.read_file(part),
            conversation.read_file_at(ADDRESS),
            conversation.file_link(part),
        ]

    async def test_past_its_retention_it_is_removed_without_asking(self, backend, fetched) -> None:
        conversation = self._conversation(StoredFileLinks(FileUploadManager(backend), now=lambda: NOW + timedelta(days=30)))

        with turn_of(OWNER, conversation):
            for read in self._reads(conversation):
                with pytest.raises(ConversationFileRemovedError) as removed:
                    await read
                assert str(removed.value) == self.REMOVED
            with pytest.raises(ModelFileRemovedError):
                await read_file_for_model(ADDRESS, name="a.pdf", stored=StoredFile.of(_stored_part()))

        assert fetched == []
        assert backend.asked_by == []

    @pytest.mark.parametrize("carrier", [OWNER, OTHER])
    async def test_gone_by_the_storages_word_it_is_removed(self, conversation, backend, fetched, carrier) -> None:
        backend.failure = UploadFailure(FileUploadErrorCode.STORAGE_FILE_REMOVED)

        with turn_of(carrier, conversation):
            for read in self._reads(conversation):
                with pytest.raises(ConversationFileRemovedError):
                    await read
            with pytest.raises(ModelFileRemovedError):
                await read_file_for_model(ADDRESS, name="a.pdf")

        assert fetched == []
        assert backend.asked_by == [carrier]
