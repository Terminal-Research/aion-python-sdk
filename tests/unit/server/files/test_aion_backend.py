"""The Aion Files API backend: request shape, retry, and failure classification.

Every test speaks to a mocked transport - nothing here reaches the platform.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from a2a.types import TaskArtifactUpdateEvent
from aion.api import AionFileClient, AionTokenUnavailableError, PrincipalSelector
from aion.core.a2a import FileActionPayload, file_artifact
from aion.core.a2a.files import StoredFile, forget_stored_file
from aion.core.constants.a2a import MESSAGING_EXTENSION_URI_V1
from aion.core.principal import Principal
from aion.core.runtime.context import (
    AionRuntimeContext, ForwardedAttribution,
)
from aion.server.files.storage import (
    FileUpload,
    FileUploadErrorCode,
    FileUploadManager,
    UploadFailure,
    UploadReceipt,
    resolve_upload_context,
)
from aion.server.files.storage.backends.aion import (
    AionFileStorageBackend,
)
from aion.server.files.a2a.part_transformer import A2AFileTransformer

from tests.unit.support.files import ORG, upload_context


class StaticTokenManager:
    def __init__(self, token: str | None = "token") -> None:
        self._token = token

    async def get_token(self) -> str | None:
        return self._token


def accepted(file_id: str = "file-1") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": file_id,
            "url": f"https://files.aion.test/{file_id}",
            "versionId": "v-1",
            "revision": 1,
        },
    )


def granted(file_id="file-1", version_id="v-1") -> httpx.Response:
    return httpx.Response(200, json={
        "id": file_id, "versionId": version_id,
        "url": f"https://api.aion.test/files/{file_id}/versions/{version_id}/content?grant=secret",
        "accessExpiresAt": "2026-10-06T01:00:00Z", "retentionExpiresAt": None,
    })


def backend(handler, *, token="token", attempts=3, grant_handler=None) -> AionFileStorageBackend:
    async def dispatch(request):
        if request.url.path.endswith("/grants"):
            if grant_handler is not None:
                return await grant_handler(request)
            segments = request.url.path.split("/")
            return granted(segments[2], segments[4])
        return await handler(request)

    client = AionFileClient(
        jwt_manager=StaticTokenManager(token),
        base_url="https://api.aion.test",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(dispatch)),
    )
    return AionFileStorageBackend(client, max_attempts=attempts, backoff_seconds=0)


def upload(name="report.pdf", data=b"%PDF") -> FileUpload:
    return FileUpload(data=data, media_type="application/pdf", filename=name)


class TestRequestShape:
    @pytest.mark.parametrize("action,expected", [
        (None, "2030-01-31T12:00:00Z"),
        (FileActionPayload(), None),
        (FileActionPayload(retention_expires_at=None), None),
        (FileActionPayload(retention_expires_at="2099-01-01T00:00:00Z"),
         "2099-01-01T00:00:00Z"),
    ])
    async def test_file_action_controls_actual_upload_retention(
        self, monkeypatch, action, expected,
    ):
        """Builder metadata reaches the Files API without collapsing null."""
        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2030, 1, 1, 12, tzinfo=timezone.utc)

        monkeypatch.setattr("aion.server.files.storage.backends.aion.datetime", FixedClock)
        requests = []

        async def handle(request):
            requests.append(request)
            assert request.url.params.get("retentionExpiresAt") == expected
            return accepted()

        transformer = A2AFileTransformer(FileUploadManager(backend(handle)))
        artifact = file_artifact(
            b"%PDF", mime_type="application/pdf", name="report.pdf", file_action=action,
        )
        event = TaskArtifactUpdateEvent(task_id="task", context_id="context", artifact=artifact)
        result = (await transformer.transform(event, upload_context=upload_context())).event

        assert len(requests) == 1
        # The part keeps the version's address, which works only with
        # authorization: the grant is no part of what is stored.
        assert result.artifact.parts[0].url == "https://api.aion.test/files/file-1/versions/v-1/content"
        assert not result.artifact.parts[0].raw
        stored = result.artifact.parts[0]
        # The part keeps what the agent wrote and gains the reference to the file.
        reference = StoredFile.of(stored)
        assert (reference.file_id, reference.version_id) == ("file-1", "v-1")
        assert reference.access_expires_at is None
        assert forget_stored_file(stored)
        assert stored.metadata == artifact.parts[0].metadata
        if action is not None:
            assert MESSAGING_EXTENSION_URI_V1 in result.artifact.extensions

    @pytest.mark.parametrize("direct", [False, True])
    async def test_direct_and_contextual_delivery_use_same_callback_for_grant(self, direct):
        attribution = (None
                       if direct else ForwardedAttribution("signed-without-distribution"))
        context = resolve_upload_context(AionRuntimeContext(callback_attribution=attribution))
        seen = []

        async def handle(request):
            seen.append(request)
            assert "organizationId" not in request.url.params
            assert request.headers["Authorization"] == "Bearer token"
            assert "Aion-Principal-Selector" not in request.headers
            if direct:
                assert "Aion-Caller-Id" not in request.headers
                assert "Aion-Usage-Attribution" not in request.headers
            else:
                assert request.headers["Aion-Usage-Attribution"] == attribution.carrier
                assert "Aion-Caller-Id" not in request.headers
            return granted() if request.url.path.endswith("/grants") else accepted()

        result = await backend(handle, grant_handler=handle).store(upload(), context=context)
        assert isinstance(result, UploadReceipt)
        assert len(seen) == 2

    async def test_explicit_retention_is_not_recalculated_on_retry(self):
        deadlines = []
        deadline = datetime(2099, 1, 1, tzinfo=timezone.utc)

        async def handle(request):
            deadlines.append(request.url.params["retentionExpiresAt"])
            return httpx.Response(503) if len(deadlines) == 1 else accepted()

        result = await backend(handle).store(
            replace(upload(), retention_expires_at=deadline), context=upload_context(),
        )
        assert isinstance(result, UploadReceipt)
        assert deadlines == ["2099-01-01T00:00:00Z"] * 2

    async def test_stored_file_becomes_a_receipt(self):
        seen: list[httpx.Request] = []

        async def handle(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return accepted()

        before = datetime.now(timezone.utc)
        outcome = await backend(handle).store(upload(), context=upload_context())
        after = datetime.now(timezone.utc)

        assert outcome == UploadReceipt(
            uri="https://api.aion.test/files/file-1/versions/v-1/content",
            link="https://api.aion.test/files/file-1/versions/v-1/content?grant=secret",
            file_id="file-1",
            version_id="v-1",
            revision=1,
            access_expires_at="2026-10-06T01:00:00Z",
        )
        request = seen[0]
        assert request.method == "POST"
        assert request.url.path == "/files"
        assert request.url.params["organizationId"] == ORG
        assert request.url.params["purpose"] == "AgentArtifact"
        deadline = datetime.fromisoformat(request.url.params["retentionExpiresAt"])
        assert before + timedelta(days=30) <= deadline <= after + timedelta(days=30)
        assert request.url.params["byteSize"] == "4"
        assert request.url.params["operationId"]
        assert request.headers["Authorization"] == "Bearer token"

    async def test_request_forwards_carrier_without_claiming_a_principal(self):
        seen: list[httpx.Request] = []

        async def handle(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return accepted()

        context = upload_context(
            usage_attribution="opaque-carrier",
        )
        await backend(handle).store(upload(), context=context)

        headers = seen[0].headers
        assert "Aion-Principal-Selector" not in headers
        assert headers["Aion-Usage-Attribution"] == "opaque-carrier"

    async def test_file_name_is_sanitized_before_it_leaves(self):
        seen: list[bytes] = []

        async def handle(request: httpx.Request) -> httpx.Response:
            seen.append(request.content)
            return accepted()

        await backend(handle).store(
            upload(name='../../x y;"z".pdf'), context=upload_context()
        )
        assert b'filename="x-y-z.pdf"' in seen[0]
        assert b"../" not in seen[0]

    async def test_batch_outcomes_keep_their_positions(self):
        async def handle(request: httpx.Request) -> httpx.Response:
            if b"second" in request.content:
                return httpx.Response(422, json={"message": "no"})
            return accepted()

        outcomes = await backend(handle).store_many(
            [upload(data=b"first"), upload(data=b"second"), upload(data=b"third")],
            context=upload_context(),
        )
        assert isinstance(outcomes[0], UploadReceipt)
        assert isinstance(outcomes[1], UploadFailure)
        assert isinstance(outcomes[2], UploadReceipt)


class TestRetry:
    async def test_token_outage_is_retryable_for_uploads_and_grants(self, monkeypatch):
        from unittest.mock import AsyncMock

        service = backend(None, attempts=2)
        obtain = AsyncMock(side_effect=AionTokenUnavailableError("token issuance unavailable", 503))
        monkeypatch.setattr(StaticTokenManager, "get_token", obtain)

        upload_failure = await service.store(upload(), context=upload_context())
        grant_failure = await service.renew_link("file-1", "v-1")

        for failure in (upload_failure, grant_failure):
            assert isinstance(failure, UploadFailure)
            assert failure.error_code == FileUploadErrorCode.STORAGE_UNAVAILABLE
            assert failure.retryable
        assert obtain.await_count == 3

    async def test_operation_id_is_stable_across_attempts(self):
        """A retry after a lost answer must not create a second File."""
        ids: list[str] = []
        deadlines: list[str] = []

        async def handle(request: httpx.Request) -> httpx.Response:
            ids.append(request.url.params["operationId"])
            deadlines.append(request.url.params["retentionExpiresAt"])
            return httpx.Response(503) if len(ids) < 3 else accepted()

        outcome = await backend(handle).store(upload(), context=upload_context())

        assert isinstance(outcome, UploadReceipt)
        assert len(set(ids)) == 1 and len(ids) == 3
        assert len(set(deadlines)) == 1

    async def test_unavailable_after_the_last_attempt(self):
        calls = 0

        async def handle(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(503)

        outcome = await backend(handle, attempts=2).store(upload(), context=upload_context())

        assert outcome.error_code is FileUploadErrorCode.STORAGE_UNAVAILABLE
        assert outcome.retryable is True
        assert calls == 2

    async def test_transport_errors_are_retried(self):
        calls = 0

        async def handle(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise httpx.ConnectError("refused", request=request)
            return accepted()

        outcome = await backend(handle).store(upload(), context=upload_context())
        assert isinstance(outcome, UploadReceipt)
        assert calls == 2

    async def test_a_rejection_is_not_retried(self):
        calls = 0

        async def handle(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(422, json={"message": "bad purpose"})

        outcome = await backend(handle).store(upload(), context=upload_context())

        assert outcome.error_code is FileUploadErrorCode.STORAGE_REJECTED
        assert outcome.retryable is False
        assert outcome.client_fault is True
        assert calls == 1


class TestCredentials:
    async def test_refused_credentials_name_themselves(self):
        async def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401)

        outcome = await backend(handle).store(upload(), context=upload_context())

        assert outcome.error_code is FileUploadErrorCode.STORAGE_UNAUTHORIZED
        assert outcome.retryable is False and outcome.client_fault is False
        reason = str(outcome.cause)
        assert reason.startswith("Files API refuses the agent's credentials for the upload")
        assert reason.endswith("(HTTP 401)")

    async def test_the_backend_logs_nothing_itself(self, caplog):
        """Whoever drops the file writes its one line; a second would repeat it."""
        async def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403)

        with caplog.at_level("INFO", logger="aion.server.files.storage.backends.aion"):
            await backend(handle).store(upload(), context=upload_context())

        assert not [r for r in caplog.records if r.name.endswith("backends.aion")]

    async def test_no_token_means_no_request(self):
        async def handle(request: httpx.Request) -> httpx.Response:
            pytest.fail("must not reach the API without a token")

        outcome = await backend(handle, token=None).store(upload(), context=upload_context())
        assert outcome.error_code is FileUploadErrorCode.STORAGE_UNAUTHORIZED


class TestPermissions:
    """A 403 is a principal the API will not let write here, not a bad secret."""

    async def test_missing_daemon_preserves_configuration_error_without_retry(self):
        from aion.core.exceptions import AionDaemonIdentityRequired
        attempts = []
        async def handle(request: httpx.Request) -> httpx.Response:
            attempts.append(request)
            return httpx.Response(409, json={"error": {
                "code": "daemon_identity_required", "retryable": False,
            }})
        outcome = await backend(handle).store(upload(), context=upload_context())
        assert outcome.error_code is FileUploadErrorCode.NO_DAEMON_IDENTITY
        assert outcome.retryable is False and outcome.client_fault is False
        assert isinstance(outcome.cause.__cause__, AionDaemonIdentityRequired)
        assert len(attempts) == 1

    async def test_a_missing_daemon_names_its_resource_operation_and_behalf(self):
        """What to assign and where comes from the API; the request is the SDK's."""
        operations = []

        async def handle(request: httpx.Request) -> httpx.Response:
            operations.append(request.url.params["operationId"])
            return httpx.Response(409, json={"error": {
                "code": "daemon_identity_required",
                "resourceType": "Deployment",
                "resourceId": "deployment-1",
            }})

        outcome = await backend(handle).store(upload(), context=upload_context())

        assert str(outcome.cause) == (
            f"Files API has no daemon identity for the upload (operation {operations[0]}) "
            "on behalf of the deployment's daemon: Assign a daemon identity to "
            "Deployment deployment-1 in the deployment or agent environment's "
            "Identity tab before making this callback (daemon_identity_required)."
        )

    async def test_a_refused_upload_names_its_operation_and_behalf(self):
        """The operation id is what the platform logs the refused request under."""
        operations = []

        async def handle(request: httpx.Request) -> httpx.Response:
            operations.append(request.url.params["operationId"])
            return httpx.Response(403, text="Forbidden", headers={"x-request-id": "req-7"})

        context = upload_context(usage_attribution="opaque-carrier")
        outcome = await backend(handle).store(upload(), context=context)

        assert outcome.error_code is FileUploadErrorCode.STORAGE_FORBIDDEN
        assert outcome.retryable is False and outcome.client_fault is False
        assert str(outcome.cause) == (
            f"Files API does not permit the upload (operation {operations[0]}) on "
            "behalf of the request's signed usage attribution "
            "(HTTP 403: Forbidden (request id req-7))"
        )
        assert "opaque-carrier" not in str(outcome.cause)
        assert isinstance(outcome.cause.__cause__, httpx.HTTPStatusError)

    async def test_a_carrierless_request_names_the_deployment_daemon(self):
        async def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403)

        context = resolve_upload_context(
            AionRuntimeContext(callback_attribution=None)
        )
        outcome = await backend(handle).store(upload(), context=context)

        assert "on behalf of the deployment's daemon " in str(outcome.cause)

    async def test_without_request_scope_the_daemon_is_named(self):
        async def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403)

        outcome = await backend(handle).store(upload(), context=upload_context())

        assert "on behalf of the deployment's daemon " in str(outcome.cause)

    async def test_a_refused_grant_names_the_stored_file(self):
        """The upload succeeded, so the line must not claim the file was not stored."""
        async def handle(request: httpx.Request) -> httpx.Response:
            return accepted("file-7")

        async def refuse_grant(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403)

        outcome = await backend(handle, grant_handler=refuse_grant).store(
            upload(), context=upload_context()
        )

        assert outcome.error_code is FileUploadErrorCode.STORAGE_FORBIDDEN
        assert str(outcome.cause).startswith(
            "Files API does not permit the download grant for stored file file-7 "
        )


class TestResponseContract:
    async def test_response_without_a_url_is_a_failure(self, caplog):
        """A stored file nobody can reach is worse than none: say so, loudly."""
        async def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"id": "file-1", "secretUrl": "https://x/?sig=s3cr3t"})

        with caplog.at_level("WARNING"):
            outcome = await backend(handle).store(upload(), context=upload_context())

        assert isinstance(outcome, UploadFailure)
        assert outcome.retryable is False
        assert "no exact version identifiers" in caplog.text
        assert "s3cr3t" not in caplog.text


class TestStoredAddress:
    """Recipient delivery requires an exact-version grant, not just storage."""

    async def test_upload_url_is_replaced_by_an_exact_recipient_grant(self):
        async def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"id": "f-1", "versionId": "v-9", "url": "https://x/f-1?grant=g"},
            )

        outcome = await backend(handle).store(upload(), context=upload_context())

        assert outcome.uri == "https://api.aion.test/files/f-1/versions/v-9/content"
        assert outcome.link == "https://api.aion.test/files/f-1/versions/v-9/content?grant=secret"
        assert outcome.file_id == "f-1" and outcome.version_id == "v-9"

    async def test_missing_exact_version_never_falls_back_to_upload_url(self):
        async def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"id": "f-1", "url": "https://files.aion.test/f-1"})

        outcome = await backend(handle).store(upload(), context=upload_context())

        assert isinstance(outcome, UploadFailure)

    async def test_grant_retry_does_not_upload_again(self):
        uploads, grants = [], []

        async def handle(request):
            uploads.append(request)
            return accepted()

        async def share(request):
            grants.append(request)
            assert request.url.path == "/files/file-1/versions/v-1/grants"
            assert request.url.params["ttlSeconds"] == "3600"
            assert request.headers["Aion-Usage-Attribution"] == "opaque"
            return httpx.Response(503) if len(grants) == 1 else granted()

        outcome = await backend(handle, grant_handler=share).store(
            upload(), context=upload_context(usage_attribution="opaque"),
        )
        assert isinstance(outcome, UploadReceipt)
        assert len(uploads) == 1 and len(grants) == 2

    @pytest.mark.parametrize("result", [403, "wrong-version", "missing-expiry"])
    async def test_failed_grant_never_returns_protected_content(self, result):
        uploads, grants = [], []

        async def handle(request):
            uploads.append(request)
            return accepted()

        async def share(request):
            grants.append(request)
            if result == 403:
                return httpx.Response(403)
            response = granted(version_id="wrong" if result == "wrong-version" else "v-1")
            data = response.json()
            if result == "missing-expiry":
                data.pop("accessExpiresAt")
            return httpx.Response(200, json=data)

        outcome = await backend(handle, grant_handler=share).store(
            upload(), context=upload_context(),
        )
        assert isinstance(outcome, UploadFailure)
        assert len(uploads) == 1 and len(grants) == 1


FILE_ID = "0b7f3c1e-2d4a-4f6b-9c8d-1e2f3a4b5c6d"
VERSION_ID = "5a6b7c8d-9e0f-4a1b-8c2d-3e4f5a6b7c8d"


def addressing(base_url: str) -> tuple[AionFileStorageBackend, AionFileClient]:
    """A backend over a client storing under ``base_url``, and that client; neither sends a request."""
    async def refuse(request):
        raise AssertionError("recognising an address sends no request")

    client = AionFileClient(
        jwt_manager=StaticTokenManager(),
        base_url=base_url,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(refuse)),
    )
    return AionFileStorageBackend(client), client


class TestContentAddressRecognition:
    """The backend names the file version of its own content address, and of nothing else."""

    @pytest.mark.parametrize("base_url", [
        "https://api.aion.test",
        "https://api.aion.test/",
        "https://api.aion.test/platform/v2",
        "http://localhost:8080",
    ])
    def test_its_own_content_address_names_the_file_version(self, base_url):
        storage, client = addressing(base_url)

        reference = storage.stored_file_at(client.content_url(FILE_ID, VERSION_ID))

        assert reference == StoredFile.create(FILE_ID, VERSION_ID)
        assert reference.access_expires_at is None and reference.retention_expires_at is None

    async def test_the_address_a_stored_part_keeps_names_its_file_version(self):
        async def handle(request):
            return accepted()

        storage = backend(handle)
        outcome = await storage.store(upload(), context=upload_context())

        assert storage.stored_file_at(outcome.uri) == StoredFile.create("file-1", "v-1")
        assert FileUploadManager(storage).stored_file_at(outcome.uri) == StoredFile.create("file-1", "v-1")

    @pytest.mark.parametrize("url", [
        pytest.param(f"https://api.aion.test/files/{FILE_ID}/versions/{VERSION_ID}/content?grant=secret", id="grant-link"),
        pytest.param(f"https://api.aion.test/files/{FILE_ID}/versions/{VERSION_ID}/content?", id="empty-query"),
        pytest.param(f"https://api.aion.test/files/{FILE_ID}/versions/{VERSION_ID}/content#part", id="fragment"),
        pytest.param(f"https://files.elsewhere.test/files/{FILE_ID}/versions/{VERSION_ID}/content", id="other-host"),
        pytest.param(f"http://api.aion.test/files/{FILE_ID}/versions/{VERSION_ID}/content", id="other-scheme"),
        pytest.param(f"https://api.aion.test:8443/files/{FILE_ID}/versions/{VERSION_ID}/content", id="other-port"),
        pytest.param(f"https://user@api.aion.test/files/{FILE_ID}/versions/{VERSION_ID}/content", id="user-info"),
        pytest.param(f"https://api.aion.test/v2/files/{FILE_ID}/versions/{VERSION_ID}/content", id="other-base-path"),
        pytest.param(f"https://api.aion.test/files/{FILE_ID}/versions/{VERSION_ID}/content/", id="trailing-slash"),
        pytest.param(f"https://api.aion.test/files/{FILE_ID}/versions/{VERSION_ID}/content/more", id="longer-path"),
        pytest.param(f"https://api.aion.test/files/{FILE_ID}/versions/{VERSION_ID}", id="no-content"),
        pytest.param(f"https://api.aion.test/files/{FILE_ID}/content", id="no-version"),
        pytest.param(f"https://api.aion.test/files//versions/{VERSION_ID}/content", id="empty-file-id"),
        pytest.param(f"https://api.aion.test/files/../versions/{VERSION_ID}/content", id="dot-segment"),
        pytest.param(f"https://api.aion.test/files/%2e%2e/versions/{VERSION_ID}/content", id="escaped-segment"),
        pytest.param(f"https://api.aion.test/files/{FILE_ID}/versions/{VERSION_ID}/grants", id="other-route"),
        pytest.param("data:application/pdf;base64,JVBERi0=", id="data-url"),
        pytest.param("", id="empty"),
    ])
    def test_any_other_url_names_no_file(self, url):
        storage, _ = addressing("https://api.aion.test")

        assert storage.stored_file_at(url) is None

    def test_an_address_outside_the_base_path_names_no_file(self):
        storage, _ = addressing("https://api.aion.test/platform")

        assert storage.stored_file_at(f"https://api.aion.test/files/{FILE_ID}/versions/{VERSION_ID}/content") is None


class TestTheAddressAPartLeadsTo:
    """A download link leads to the content address it adds a grant to; the address itself leads to itself."""

    ADDRESS = f"https://api.aion.test/files/{FILE_ID}/versions/{VERSION_ID}/content"

    @pytest.mark.parametrize("url", [
        pytest.param(ADDRESS, id="address"),
        pytest.param(f"{ADDRESS}?grant=secret", id="grant-link"),
        pytest.param(f"{ADDRESS}?grant=secret&expires=1", id="any-query"),
        pytest.param(f"{ADDRESS}?", id="empty-query"),
    ])
    def test_it_is_the_content_address_and_its_file_version(self, url):
        storage, _ = addressing("https://api.aion.test")

        assert storage.stored_address(url) == (self.ADDRESS, StoredFile.create(FILE_ID, VERSION_ID))
        assert FileUploadManager(storage).stored_address(url) == (self.ADDRESS, StoredFile.create(FILE_ID, VERSION_ID))

    @pytest.mark.parametrize("url", [
        pytest.param(f"{ADDRESS}#part", id="fragment"),
        pytest.param(f"https://files.elsewhere.test/files/{FILE_ID}/versions/{VERSION_ID}/content?grant=s", id="other-host"),
        pytest.param(f"https://api.aion.test/files/{FILE_ID}/versions/{VERSION_ID}/grants?grant=s", id="other-route"),
        pytest.param("", id="empty"),
    ])
    def test_any_other_url_leads_to_no_file(self, url):
        storage, _ = addressing("https://api.aion.test")

        assert storage.stored_address(url) is None


class TestLifecycle:
    async def test_from_settings_refuses_to_start_without_credentials(self, monkeypatch):
        from aion.core.settings import api_settings
        from aion.server.settings import app_settings

        monkeypatch.setattr(app_settings, "file_storage_backend", "aion")
        monkeypatch.setattr(api_settings, "client_id", None)
        monkeypatch.setattr(api_settings, "client_secret", "s")

        with pytest.raises(ValueError, match="AION_CLIENT_ID"):
            FileUploadManager.from_settings()

    async def test_from_settings_builds_the_backend_with_credentials(self, monkeypatch):
        from aion.core.settings import api_settings
        from aion.server.settings import app_settings

        monkeypatch.setattr(app_settings, "file_storage_backend", "aion")
        monkeypatch.setattr(api_settings, "client_id", "id")
        monkeypatch.setattr(api_settings, "client_secret", "s")

        manager = FileUploadManager.from_settings()
        assert isinstance(manager._backend, AionFileStorageBackend)
        await manager.aclose()

    async def test_aclose_closes_the_client(self):
        closed = []

        class Client(AionFileClient):
            async def aclose(self) -> None:
                closed.append(True)

        client = Client(jwt_manager=StaticTokenManager(), base_url="https://api.aion.test")
        await AionFileStorageBackend(client).aclose()
        assert closed == [True]


class TestRenewLink:
    """A new download grant for a File version stored earlier."""

    async def test_a_new_link_names_the_same_file_and_version(self):
        async def never_uploads(request):
            raise AssertionError("renewing a link uploads nothing")

        outcome = await backend(never_uploads).renew_link("file-1", "v-1")

        assert outcome == UploadReceipt(
            uri="https://api.aion.test/files/file-1/versions/v-1/content",
            link="https://api.aion.test/files/file-1/versions/v-1/content?grant=secret",
            file_id="file-1",
            version_id="v-1",
            access_expires_at="2026-10-06T01:00:00Z",
        )

    async def test_outside_a_turn_no_attribution_is_sent(self):
        seen = []

        async def grant(request):
            seen.append(request)
            return granted()

        await backend(None, grant_handler=grant).renew_link("file-1", "v-1")

        (request,) = seen
        assert request.method == "POST" and request.url.path == "/files/file-1/versions/v-1/grants"
        assert request.headers["authorization"] == "Bearer token"
        assert "aion-caller-id" not in request.headers and "aion-usage-attribution" not in request.headers
        assert request.url.params["ttlSeconds"] == "3600"

    async def test_a_request_scope_sends_its_own_attribution(self):
        seen = []

        async def grant(request):
            seen.append(request)
            return granted()

        attribution = ForwardedAttribution("signed-carrier")
        scope = resolve_upload_context(AionRuntimeContext(callback_attribution=attribution))
        await backend(None, grant_handler=grant).renew_link("file-1", "v-1", context=scope)

        assert seen[0].headers["aion-usage-attribution"] == attribution.carrier
        assert "aion-caller-id" not in seen[0].headers

    @pytest.mark.parametrize("status,code,retryable", [
        (403, FileUploadErrorCode.STORAGE_FORBIDDEN, False),
        (401, FileUploadErrorCode.STORAGE_UNAUTHORIZED, False),
        (404, FileUploadErrorCode.STORAGE_REJECTED, False),
        (503, FileUploadErrorCode.STORAGE_UNAVAILABLE, True),
    ])
    async def test_a_refusal_is_reported_after_one_attempt(self, status, code, retryable):
        attempts = []

        async def grant(request):
            attempts.append(request)
            return httpx.Response(status, text="refused")

        outcome = await backend(None, grant_handler=grant).renew_link("file-1", "v-1")

        assert isinstance(outcome, UploadFailure)
        assert (outcome.error_code, outcome.retryable) == (code, retryable)
        assert len(attempts) == 1

    @pytest.mark.parametrize("status,code", [(404, "file_not_found"), (410, "file_expired"), (409, "file_expired")])
    async def test_a_file_the_storage_no_longer_holds_is_removed(self, status, code):
        """The Files API names a file that no longer exists by its error code, whatever the status."""

        async def grant(request):
            return httpx.Response(status, json={"error": {"code": code, "message": "Gone"}})

        outcome = await backend(None, grant_handler=grant).renew_link("file-1", "v-1")

        assert isinstance(outcome, UploadFailure)
        assert (outcome.error_code, outcome.retryable) == (FileUploadErrorCode.STORAGE_FILE_REMOVED, False)

    async def test_another_code_is_judged_by_its_status(self):
        async def grant(request):
            return httpx.Response(404, json={"error": {"code": "invalid_file_request"}})

        outcome = await backend(None, grant_handler=grant).renew_link("file-1", "v-1")

        assert outcome.error_code is FileUploadErrorCode.STORAGE_REJECTED

    async def test_storage_that_cannot_be_reached_is_a_failure(self):
        async def grant(request):
            raise httpx.ConnectError("no route")

        outcome = await backend(None, grant_handler=grant).renew_link("file-1", "v-1")

        assert isinstance(outcome, UploadFailure)
        assert outcome.error_code is FileUploadErrorCode.STORAGE_UNAVAILABLE and outcome.retryable

    async def test_a_grant_for_another_version_is_not_accepted(self):
        async def grant(request):
            return granted(version_id="v-2")

        outcome = await backend(None, grant_handler=grant).renew_link("file-1", "v-1")

        assert isinstance(outcome, UploadFailure)

    async def test_a_backend_without_links_gives_none(self):
        from aion.server.files.storage import StubFileStorageBackend

        assert await StubFileStorageBackend().renew_link("file-1", "v-1") is None
        assert await FileUploadManager(StubFileStorageBackend()).renew_link("file-1", "v-1") is None

    async def test_a_closed_manager_refuses(self):
        async def grant(request):
            raise AssertionError("a closed manager asks nothing")

        manager = FileUploadManager(backend(None, grant_handler=grant))
        await manager.aclose()

        outcome = await manager.renew_link("file-1", "v-1")

        assert isinstance(outcome, UploadFailure) and outcome.error_code is FileUploadErrorCode.STORAGE_CLOSED
