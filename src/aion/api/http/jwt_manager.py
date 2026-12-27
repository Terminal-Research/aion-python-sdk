"""JWT management utilities for Aion API clients."""

from __future__ import annotations
import logging

import asyncio
import threading
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import httpx
import jwt

from aion.api.exceptions import (
    AionAuthenticationError, AionCredentialsNotConfiguredError,
    AionCredentialsRejectedError, AionTokenUnavailableError,
)
from aion.core.principal import canonical_uuid
from aion.core.runtime.context._execution import _Owner
from aion.core.settings import api_settings

from .client import AionHttpClient, auth_tokens_url

logger = logging.getLogger(__name__)

VERSION_SUBJECT_TYPE = "Version"
"""Value of the ``sub_type`` claim on a token issued to a deployment version.

A token minted from ``AION_CLIENT_ID``/``AION_CLIENT_SECRET`` is already scoped
to one version, and its ``sub`` is that version's id. Other principals - a user,
notably - authenticate against the same endpoint and put their own id in ``sub``,
so the type has to be checked before the subject is read as a version.
"""


def describe_exception(ex: BaseException) -> str:
    """Render an exception for a log line, keeping the type when the message is empty.

    httpx network failures - ConnectTimeout, ReadTimeout, ConnectError - carry an
    empty ``str()``. Formatting one with "%s" produces a line that trails off after
    the colon and names neither what failed nor why, which is exactly the case a
    reader of an authentication failure most needs to distinguish.
    """
    text = str(ex)
    return f"{type(ex).__name__}: {text}" if text else type(ex).__name__


def describe_lifetime(token: "Token") -> str:
    """Say how long a token is good for, in the reader's own clock.

    Expiry is held in UTC, while log timestamps are written in local time. A bare
    UTC expiry printed beside them reads as a token that died hours before it was
    issued, so it is converted here and led by the remaining lifetime, which is
    the part worth knowing at a glance.
    """
    remaining = int((token.expires_at - datetime.now(tz=timezone.utc)).total_seconds())
    lifetime = f"{remaining}s" if abs(remaining) < 120 else f"{remaining // 60}m"
    expires_at = token.expires_at.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    return f"valid for {lifetime} (expires {expires_at})"


def describe_principal(token: "Token") -> str:
    """Say who a token authenticates as, for a line that explains a refusal.

    A version withheld from a caller is otherwise indistinguishable from one that
    was never issued: both surface as ``None``, and the claims that decided it are
    decoded and dropped in the same breath. Naming the principal turns "no version"
    into "not that kind of token", which is the difference between a wrong client
    id and an issuer that renamed a claim.
    """
    if token.subject_type is None:
        return "an unidentified principal (no sub_type claim)"
    return f"{token.subject_type} {token.subject}"


@dataclass
class Token:
    """
    Represents an authentication token with the metadata it carries.

    This dataclass encapsulates a JWT token string along with its expiration
    timestamp and the identity it authenticates as, providing convenient
    methods for checking token validity and expiration status.

    Identity is held twice on purpose. ``version_id`` is the fact consumers act
    on, already judged; ``subject`` and ``subject_type`` are what the token
    claimed, kept verbatim so a withheld version can be explained rather than
    just observed. Only the claim pair is a transcription, and only because
    something reads it: see :func:`describe_principal`.

    Attributes:
        value (str): The JWT token string
        expires_at (datetime): Token expiration timestamp in UTC
        version_id (Optional[str]): The deployment version this token
            authenticates as, or ``None`` for any other principal
        subject (Optional[str]): The ``sub`` claim as issued - the id of
            whatever principal this token belongs to
        subject_type (Optional[str]): The ``sub_type`` claim as issued - what
            kind of principal ``subject`` identifies
        organization_id: Workspace when the credential is workspace-scoped.
    """

    value: str
    expires_at: datetime
    version_id: Optional[str] = None
    subject: Optional[str] = None
    subject_type: Optional[str] = None
    organization_id: Optional[str] = None

    @classmethod
    def from_jwt(cls, token: str) -> "Token":
        """Create Token instance from JWT string by decoding its claims.

        Decodes the JWT token to extract the expiration timestamp and the
        deployment version the token is scoped to, and creates a Token instance
        with the original token string alongside them.

        The version is withheld unless ``sub_type`` says the subject is one.
        Other principals - a user, notably - authenticate against the same
        endpoint and put their own id in the same claim, so reading ``sub``
        unguarded would hand back a user id for a version id and register a
        deployment under it.

        The signature is deliberately not verified. This token was just issued
        by the Aion auth endpoint over TLS and no local trust decision rests on
        it - the server validates it again on every request - and the SDK has no
        public key to verify it with.

        Args:
            token (str): JWT token string to decode
        """
        payload = jwt.decode(token, options={"verify_signature": False})
        exp = datetime.fromtimestamp(payload["exp"], tz=timezone.utc)
        subject = payload.get("sub")
        subject_type = payload.get("sub_type")
        return cls(
            value=token,
            expires_at=exp,
            version_id=subject if subject_type == VERSION_SUBJECT_TYPE else None,
            subject=subject,
            subject_type=subject_type,
            organization_id=payload.get("org_id"),
        )

    @property
    def expired(self) -> bool:
        """Check if the token has expired.

        Compares the current UTC time with the token's expiration timestamp
        to determine if the token is no longer valid.
        """
        return datetime.now(tz=timezone.utc) >= self.expires_at

    @property
    def expires_soon(self) -> bool:
        """Check if the token expires within 1 minute.

        Determines if the token will expire soon (within 1 minute) to allow
        for proactive token refresh before expiration.
        """
        return datetime.now(tz=timezone.utc) >= self.expires_at - timedelta(minutes=1)


class AionAuthState:
    """
    Process-wide latch for whether Aion authentication is worth attempting.

    Authentication is an all-or-nothing property of a process: once the platform
    rejects the configured credentials, every consumer in that process is
    equally dead, and once credentials are absent no consumer can do anything
    about it. Keeping that decision here means it is reported once — on the
    transition — instead of once per call site, and that the async and sync
    refresh paths share a single guard rather than racing two separate locks.

    Agent processes are forked from the CLI parent, so a child inherits this
    latch as-is: whatever the parent already discovered, the child does not
    rediscover and re-report.
    """

    def __init__(self) -> None:
        self._failed = False
        self._reported = False
        self._lock = threading.Lock()

    @property
    def failed(self) -> bool:
        """Whether a 401 has latched authentication off for this process."""
        return self._failed

    @property
    def can_attempt(self) -> bool:
        """Whether a token refresh is worth making right now."""
        if not api_settings.auth_configured:
            self._report_unconfigured()
            return False
        with self._lock:
            if self._failed:
                return False
            self._reported = False
            return True

    def require_credentials(self) -> None:
        """Raise the reason token issuance is disabled before touching the network."""
        if not self.can_attempt:
            if not api_settings.auth_configured:
                raise AionCredentialsNotConfiguredError(
                    "Set AION_CLIENT_ID and AION_CLIENT_SECRET to authenticate with Aion.")
            raise AionCredentialsRejectedError(auth_tokens_url())

    def mark_failed(self) -> bool:
        """Latch authentication off after a 401. Only the first rejection needs logging."""
        with self._lock:
            first = not self._failed
            self._failed = True
            self._reported = True
            return first

    def mark_succeeded(self) -> None:
        """Clear the latch so a later failure is reported again."""
        with self._lock:
            self._failed = False
            self._reported = False

    def reset(self) -> None:
        """Forget both the failure and the fact that it was reported."""
        self.mark_succeeded()

    def _report_unconfigured(self) -> None:
        """Explain once that authentication is unconfigured, not broken."""
        with self._lock:
            if self._reported:
                return
            self._reported = True

        logger.info(
            "Aion authentication is not configured "
            "(AION_CLIENT_ID/AION_CLIENT_SECRET are not set). "
            "Platform features are unavailable."
        )


class AionJWTManager(ABC):
    """
    Thread-safe JWT token manager without automatic refresh.

    This manager handles the lifecycle of JWT tokens including:
    - Thread-safe access using asyncio locks
    - Caching of valid tokens to minimize API calls

    Async callers on the same event loop share one refresh. The synchronous
    implementation uses a separate lock and shares the token cache.
    """

    def __init__(self) -> None:
        self._token: Optional[Token] = None
        self._lock = asyncio.Lock()
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._state_lock = threading.Lock()
        self._generation = 0
        self._last_auth_error: Optional[str] = None

    @property
    def last_auth_error(self) -> Optional[str]:
        """Diagnostic for the most recent failed refresh, cleared after a success."""
        return self._last_auth_error

    def _loop_lock(self) -> asyncio.Lock:
        """Return an ``asyncio.Lock`` owned by the currently running loop.

        This manager is a module-level singleton built before any loop exists,
        and agent processes are forked from the CLI parent, so one instance
        outlives several event loops. An ``asyncio.Lock`` binds to the first
        loop that contends for it and raises in every other one, so the lock is
        rebuilt whenever the running loop changes. Waiters are only discarded
        when the loop they belonged to is already gone.
        """
        loop = asyncio.get_running_loop()
        with self._state_lock:
            if self._lock_loop is not loop:
                self._lock = asyncio.Lock()
                self._lock_loop = loop
            return self._lock

    async def get_token(self) -> str:
        """Return a usable bearer token, refreshing it when close to expiry.

        Raises:
            AionCredentialsNotConfiguredError: Client credentials are missing.
            AionCredentialsRejectedError: Aion rejected the credentials.
            AionTokenUnavailableError: The token endpoint is temporarily unavailable.
            AionAuthenticationError: The endpoint could not supply a usable token.
        """
        async with self._loop_lock():
            with self._token_request():
                if self.should_refresh_token():
                    await self._refresh_token()
                return self._usable_token().value

    def _owner_for(self, bearer: str) -> _Owner | None:
        """Read ownership only for the active token issued to this manager."""
        token = self._token
        if token is None or token.value != bearer or token.expired or not canonical_uuid(token.version_id):
            return None
        if token.organization_id is not None and not canonical_uuid(token.organization_id):
            return None
        return _Owner(token.version_id, token.organization_id)

    async def get_version_id(self) -> Optional[str]:
        """Return the version ID if available during optional version discovery.

        Returns None when a token cannot be obtained or identifies a different principal.
        """
        try:
            bearer = await self.get_token()
        except AionAuthenticationError:
            return None
        token = self._token
        if token is None or token.value != bearer:
            return None
        if token.version_id is None:
            logger.debug(
                "Access token authenticates as %s, not a deployment version",
                describe_principal(token))
        return token.version_id

    def _usable_token(self) -> Token:
        token = self._token
        if token is None or token.expired:
            raise AionAuthenticationError(f"{auth_tokens_url()} did not supply an unexpired access token.")
        return token

    @contextmanager
    def _token_request(self) -> Iterator[int]:
        """Keep the outcome of an in-flight request within the generation that started it."""
        generation = self._begin_token_request()
        try:
            yield generation
        except Exception as cause:
            failure = self._issuance_error(cause)
            with self._state_lock:
                self._check_generation(generation)
                report = self._remember_auth_error(failure)
            if report:
                self._log_auth_error(failure, cause)
            if failure is cause:
                raise
            raise failure from cause
        self._check_generation(generation)

    def _begin_token_request(self) -> int:
        with self._state_lock:
            return self._generation

    def _check_generation(self, generation: int) -> None:
        if generation != self._generation:
            raise AionTokenUnavailableError(
                "The Aion token was cleared during the request. Request a new token."
            ) from None

    @staticmethod
    def _issuance_error(cause: Exception) -> AionAuthenticationError:
        """Classify only the credential exchange. Never include response bodies or tokens."""
        endpoint = auth_tokens_url()
        status = cause.status_code if isinstance(cause, AionAuthenticationError) else None
        if isinstance(cause, (AionCredentialsRejectedError, AionTokenUnavailableError)):
            return cause
        if status == 401:
            return AionCredentialsRejectedError(endpoint)
        if isinstance(cause, AionAuthenticationError) and status is None:
            return cause
        reason = f"HTTP {status}" if status is not None else type(cause).__name__
        message = f"Could not obtain an Aion access token from {endpoint} ({reason})."
        if (isinstance(cause, (httpx.TransportError, TimeoutError))
                or status in (408, 425, 429) or (status is not None and 500 <= status < 600)):
            return AionTokenUnavailableError(message, status)
        return AionAuthenticationError(message, status)

    def _remember_auth_error(self, failure: AionAuthenticationError) -> bool:
        """Remember the current failure under the state lock and report whether to log it."""
        self._last_auth_error = str(failure)
        return True

    @staticmethod
    def _log_auth_error(failure: AionAuthenticationError, cause: Exception) -> None:
        retryable = isinstance(failure, AionTokenUnavailableError)
        logger.log(
            logging.WARNING if retryable else logging.ERROR,
            "Aion authentication failed: %s%s",
            failure,
            " Refresh will be retried on the next token request." if retryable else "",
            exc_info=isinstance(cause, (httpx.TransportError, TimeoutError)),
        )

    def should_refresh_token(self) -> bool:
        """
        Check if the current token needs refresh.

        Determines whether a token refresh is needed based on:
        - No token exists (first time)
        - Current token has expired
        - Current token expires within 1 minute
        """
        token = self._token
        return token is None or token.expires_soon

    @abstractmethod
    async def _refresh_token(self) -> None:
        """Refresh the token using custom logic."""

    def clear_token(self) -> None:
        """Clear the stored token from cache.

        The next request obtains a fresh token. An exchange already in
        progress cannot restore the cleared token.
        """
        with self._state_lock:
            self._invalidate_token()

    def _invalidate_token(self) -> None:
        """Discard cached and in-flight tokens while holding the state lock."""
        self._generation += 1
        self._token = None


class AionRefreshingJWTManager(AionJWTManager):
    """
    Thread-safe JWT token manager with automatic refresh capabilities.

    Integrates with :class:`AionHttpClient` for authentication.
    """

    def __init__(self) -> None:
        super().__init__()
        self._client = AionHttpClient()
        self._auth_state = AionAuthState()
        self._sync_lock = threading.Lock()

    def _begin_token_request(self) -> int:
        generation = super()._begin_token_request()
        self._auth_state.require_credentials()
        return generation

    def _remember_auth_error(self, failure: AionAuthenticationError) -> bool:
        if isinstance(failure, AionCredentialsRejectedError) and not self._auth_state.mark_failed():
            return False
        return super()._remember_auth_error(failure)

    def _store_token(self, data: Dict[str, Any], generation: int) -> None:
        """Publish a fresh token only while the deployment still has usable credentials."""
        token_value = data.get("accessToken")
        if not isinstance(token_value, str) or not token_value:
            raise AionAuthenticationError(f"{auth_tokens_url()} returned no access token.")

        token = Token.from_jwt(token_value)
        if token.expired:
            raise AionAuthenticationError(f"{auth_tokens_url()} returned an expired access token.")
        with self._state_lock:
            self._check_generation(generation)
            self._auth_state.require_credentials()
            first_token = self._token is None
            self._token = token
            self._last_auth_error = None

        logger.info(
            "Token %s successfully, %s",
            "fetched" if first_token else "refreshed",
            describe_lifetime(token),
        )

    async def _refresh_token(self) -> None:
        generation = self._generation
        data = await self._client.authenticate()
        self._store_token(data, generation)

    def get_token_sync(self) -> str:
        """Return a usable bearer token with the same errors and cache as :meth:`get_token`."""
        with self._sync_lock, self._token_request() as generation:
            if self.should_refresh_token():
                self._store_token(self._client.authenticate_sync(), generation)
            return self._usable_token().value

    def reset_auth_state(self) -> None:
        """
        Reset the authentication failure state.

        Clears the failure latch and cached token, allowing fresh
        authentication attempts. Use this when credentials have been
        updated or when you want to retry authentication after a 401 error.
        """
        with self._state_lock:
            self._invalidate_token()
            self._auth_state.reset()
            self._last_auth_error = None
        logger.info("Authentication state reset. Fresh authentication will be attempted.")

    @property
    def is_auth_failed(self) -> bool:
        """
        Check if authentication has failed due to 401 error.

        Returns:
            bool: True if a 401 error occurred and no further refresh
                  attempts will be made, False otherwise.
        """
        return self._auth_state.failed


# Global instance used by the API client
aion_jwt_manager = AionRefreshingJWTManager()
