import logging
from datetime import datetime, timezone
from typing import Optional, List, Any, AsyncIterator


import httpx

from aion.core.constants import (
    AION_USAGE_ATTRIBUTION_HEADER,
    USAGE_ATTRIBUTION_EXTENSION_URI_V1,
)

from aion.api.control_plane import CapabilitySubject, PrincipalSelector
from aion.api.callback_attribution import callback_headers, reject_callback_selector
from aion.api.callback_errors import raise_callback_error
from aion.api.exceptions import AionAuthenticationError
from .generated.graphql_client.a_2_a_stream import (
    A2AStreamA2ARpcA2AJsonRpcErrorResponseGQL,
)
from aion.api.http import AionJWTManager
from aion.api.http.client import DEFAULT_HTTP_TIMEOUT_SECONDS
from aion.api.model_service_client import aion_model_principal_selector_value
from .generated.graphql_client import (
    MessageInput,
    ChatCompletionStream,
    ChatCompletionRequestInput,
    A2AJsonRpcRequestGQLInput,
    A2AServiceParameterGQLInput,
    A2AServiceParametersGQLInput,
    CapabilitySubjectGQLInput,
    A2AStream,
    ValidateAgentRegistration,
    VersionLogs,
)
from .generated.graphql_client.base_model import UNSET
from .generated.graphql_client.client import GqlClient
from .generated.graphql_client.runtime_public_urls import (
    RuntimePublicUrlsRuntimePublicUrls as RuntimePublicUrls,
)
from .generated.graphql_client.custom_mutations import Mutation

logger = logging.getLogger(__name__)


def _serialize_offset_datetime(value: datetime | str) -> str:
    """Serialize a datetime value for GraphQL OffsetDateTime inputs.

    Args:
        value (datetime | str): A datetime object or preformatted RFC 3339 string.

    Returns:
        str: RFC 3339-compatible timestamp string.
    """
    if isinstance(value, str):
        return value

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)

    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class AionGqlClient:
    """
    Lightweight wrapper over ariadne-codegen generated GraphQL client with authentication.

    This wrapper provides seamless integration with the Aion GraphQL API by handling
    JWT token authentication. It wraps the generated GqlClient from ariadne-codegen
    and manages the authentication flow. All authentication parameters (client_id,
    client_secret, and jwt_manager) must be explicitly provided during initialization.

    Attributes:
        client_id (str): Client identifier for authentication
        secret (str): Client secret for authentication
        jwt_manager (AionJWTManager): Manager used to retrieve JWT tokens
        client (Optional[GqlClient]): The underlying ariadne-codegen generated GraphQL client
    """

    def __init__(
        self,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        jwt_manager: Optional[AionJWTManager] = None,
        gql_url: Optional[str] = None,
        ws_url: Optional[str] = None,
    ):
        """
        Initialize the Aion GraphQL client.

        Args:
            client_id (Optional[str]): Client ID for authentication.
            client_secret (Optional[str]): Client secret for authentication.
            jwt_manager (Optional[AionJWTManager]): JWT manager for token handling.
            gql_url (Optional[str]): HTTP URL for requests.
            ws_url (Optional[str]): WS URL for requests.
        """
        self.client_id = client_id
        self.secret = client_secret
        self.client: Optional[GqlClient] = None
        self.jwt_manager: AionJWTManager = jwt_manager
        self.gql_url = gql_url
        self.ws_url = ws_url

        self._is_initialized = False

    @property
    def is_initialized(self) -> bool:
        return self._is_initialized

    async def initialize(self) -> "AionGqlClient":
        """
        Initialize the GraphQL client with authentication.

        This method sets up the client with proper JWT authentication
        and establishes connections for both HTTP and WebSocket endpoints.

        Raises:
            ValueError: If any required authentication parameter is not provided.
            AionAuthenticationError: If a bearer token could not be obtained.
        """
        if self.is_initialized:
            logger.warning("AionGqlClient is already initialized")
            return self

        # Validate required parameters
        if not self.client_id:
            raise ValueError("client_id is required and cannot be None or empty")
        if not self.secret:
            raise ValueError("client_secret is required and cannot be None or empty")
        if self.jwt_manager is None:
            raise ValueError("jwt_manager is required and cannot be None")
        if not self.gql_url:
            raise ValueError("gql_url is required and cannot be None or empty")
        if not self.ws_url:
            raise ValueError("ws_url is required and cannot be None or empty")

        await self._build_client()
        self._is_initialized = True
        return self

    def _validate_client_before_execute(self):
        """
        Validate that the client is properly initialized before executing operations.

        Raises:
            RuntimeError: If the client has not been initialized via initialize() method.
        """
        if not self._is_initialized:
            error_msg = "AionGqlClient is not initialized before executing operations."
            logger.error(error_msg)
            raise RuntimeError(error_msg)

    async def _execute_query(self, field: Any, operation_name: str) -> dict[str, Any]:
        """
        Execute a GraphQL query with automatic validation.

        Args:
            field: GraphQL field to query
            operation_name (str): Name of the operation for logging/debugging

        Returns:
            dict[str, Any]: Query result

        Raises:
            RuntimeError: If the client is not initialized
        """
        self._validate_client_before_execute()
        return await self.client.query(field, operation_name=operation_name)

    async def _execute_mutation(
        self, field: Any, operation_name: str
    ) -> dict[str, Any]:
        """
        Execute a GraphQL mutation with automatic validation.

        Args:
            field: GraphQL field to mutate
            operation_name (str): Name of the operation for logging/debugging

        Returns:
            dict[str, Any]: Mutation result

        Raises:
            RuntimeError: If the client is not initialized
        """
        self._validate_client_before_execute()
        return await self.client.mutation(field, operation_name=operation_name)

    async def _build_client(self):
        """
        Build and configure the underlying GraphQL client.

        Creates a new GqlClient instance with authenticated URLs for both
        HTTP and WebSocket connections. Handles JWT token retrieval and
        URL construction with proper authentication parameters.
        """
        if isinstance(self.client, GqlClient):
            logger.warning("Client already initialized")
            return

        aion_token = await self.jwt_manager.get_token()
        if not aion_token:
            raise AionAuthenticationError("The GraphQL token provider returned no access token.")

        self.client = GqlClient(
            url="{gql_url}?token={token}".format(
                gql_url=self.gql_url, token=aion_token
            ),
            ws_url="{ws_url}?token={token}".format(
                ws_url=self.ws_url, token=aion_token
            ),
            # Inject the transport rather than let the generated client build its
            # own: unconfigured, httpx gives it a 5s timeout, well under what the
            # authentication call that precedes it already allows.
            http_client=httpx.AsyncClient(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS),
        )
        self.client._forward_request_attribution = True

    async def chat_completion_stream(
        self,
        model: str,
        messages: List[MessageInput],
        stream: bool,
        principal: PrincipalSelector | str | None = None,
        **kwargs: Any
    ) -> AsyncIterator[ChatCompletionStream]:
        """Stream chat completion responses from the Aion API.

        Provides a streaming interface for chat completions, allowing real-time
        processing of AI responses.

        Args:
            model (str): The AI model to use for completion
            messages (List[MessageInput]): List of input messages for the conversation
            stream (bool): Whether to enable streaming mode
            principal: Optional principal selector.
            **kwargs (Any): Additional parameters to pass to the completion request
        """
        self._validate_client_before_execute()

        async for chunk in self.client.chat_completion_stream(
            request=ChatCompletionRequestInput(
                model=model, messages=messages, stream=stream
            ),
            principal=_to_model_principal_selector_gql_value(principal),
            **kwargs
        ):
            yield chunk

    async def a2a_stream(
        self,
        request: A2AJsonRpcRequestGQLInput,
        *,
        target: CapabilitySubject | CapabilitySubjectGQLInput,
        principal: PrincipalSelector | str | None = None,
        service_parameters: A2AServiceParametersGQLInput | None = None,
        **kwargs: Any
    ) -> AsyncIterator[A2AStream]:
        """Stream agent-to-agent JSON-RPC responses.

        Opens a websocket subscription to the A2A pipeline, yielding
        incremental JSON-RPC responses produced during agent workflow
        execution.

        Everything but the request is keyword-only, so no positional slot past
        the first carries a meaning that reordering or adding a parameter
        could silently change under an existing call.

        Args:
            request (A2AJsonRpcRequestGQLInput): JSON-RPC request payload.
            target: Capability subject addressed by the request. Build a
                distribution target with ``CapabilitySubject.distribution``.
            principal: Optional ordinary GraphQL principal, rejected for callbacks.
            service_parameters: Optional A2A transport parameters. The current
                request's opaque usage carrier is merged when one is present.
            **kwargs (Any): Additional parameters forwarded to the underlying client.
        """
        self._validate_client_before_execute()
        gql_target = _to_capability_subject_gql_input(target)
        parameters = _with_callback_attribution(service_parameters)
        if parameters is not None and any(
            item.key.casefold() == AION_USAGE_ATTRIBUTION_HEADER.casefold()
            for item in parameters.additional or ()
        ):
            reject_callback_selector(principal)

        async for chunk in self.client.a_2_a_stream(
            request=request,
            target=gql_target,
            service_parameters=parameters,
            principal=_to_principal_selector_gql_value(principal),
            **kwargs
        ):
            response = getattr(chunk, "a_2_a_rpc", None)
            if isinstance(response, A2AStreamA2ARpcA2AJsonRpcErrorResponseGQL):
                raise_callback_error({"error": response.error.model_dump()})
            yield chunk

    async def version_logs(
        self,
        start_time: datetime | str,
        **kwargs: Any
    ) -> AsyncIterator[VersionLogs]:
        """Stream log events for the authenticated deployment version.

        The backend derives the version from the authenticated client
        credentials/JWT, so callers must not provide a version or organization
        identifier.

        Args:
            start_time (datetime | str): Inclusive lower bound for log events.
                Datetimes are serialized as UTC RFC 3339 strings. Strings are
                forwarded unchanged.
            **kwargs (Any): Additional parameters forwarded to the generated
                websocket subscription client.

        Yields:
            VersionLogs: Generated GraphQL subscription payload.
        """
        self._validate_client_before_execute()

        async for chunk in self.client.version_logs(
            start_time=_serialize_offset_datetime(start_time),
            **kwargs
        ):
            yield chunk

    async def register_version(
        self,
        version_id: Optional[str] = None,
        runtime_attempt_id: Optional[str] = None,
    ):
        """Register deployment version metadata with the Aion API.

        Starts backend-side registration for the deployment version. Runtime
        metadata is resolved by the backend during registration, so this method
        no longer serializes or sends a deployment manifest.

        Args:
            version_id (Optional[str]): Version ID to register. User-authenticated
                callers should provide this value. Version-authenticated callers
                can omit it so the backend uses the authenticated version.
            runtime_attempt_id (Optional[str]): Exact hosted runtime attempt
                captured at startup. Omitted for runtimes without this proof.
        """
        from .generated.graphql_client.custom_fields import AgentBehaviorFields

        register_field = Mutation.register_version(
            version_id=version_id, runtime_attempt_id=runtime_attempt_id,
        ).fields(
            AgentBehaviorFields.id,
            AgentBehaviorFields.organization_id,
            AgentBehaviorFields.deployment_id,
            AgentBehaviorFields.version_id,
            AgentBehaviorFields.behavior_key,
            AgentBehaviorFields.name,
            AgentBehaviorFields.description,
            AgentBehaviorFields.logical_version,
            AgentBehaviorFields.kind,
            AgentBehaviorFields.configuration_schema,
            AgentBehaviorFields.agent_card,
        )
        return await self._execute_mutation(
            register_field, operation_name="RegisterVersion"
        )

    async def validate_agent_registration(
        self,
        manifest: dict[str, Any],
        behaviors: dict[str, Any],
        version_id: Optional[str] = None,
    ) -> ValidateAgentRegistration:
        """Ask the control plane whether it would register these agent declarations.

        Args:
            manifest (dict[str, Any]): The deployment manifest, as served at
                ``/.well-known/manifest.json``.
            behaviors (dict[str, Any]): For each agent id of the manifest, an
                object with its ``agentCard`` and its ``configuration`` document.
            version_id (Optional[str]): A version whose registered agents the
                declarations are compared with. Omit it for a first deployment.

        Returns:
            ValidateAgentRegistration: ``valid`` and the ``issues`` found.

        Raises:
            GraphQLClientError: Authorization and service failures, which the
                control plane reports as GraphQL errors.
        """
        self._validate_client_before_execute()
        return await self.client.validate_agent_registration(
            manifest=manifest,
            behaviors=behaviors,
            version_id=UNSET if version_id is None else version_id,
        )

    async def get_runtime_public_urls(self) -> RuntimePublicUrls | None:
        """Look up the public bases for the authenticated Version.

        Returns:
            The runtime's preview, interactive proxy and direct bases, or None
            before registration. Stable addresses and proxy addresses
            can be unavailable.

        Raises:
            AionAuthenticationError: The Version token is unavailable.
            RuntimeError: The client has not been initialized.
        """
        self._validate_client_before_execute()
        token = await self.jwt_manager.get_token()
        if not token:
            raise AionAuthenticationError("A Version token is required for URL discovery.")
        # Share the connection pool. A long-lived client's URL may contain
        # an older token and the original client may be in use concurrently.
        query = GqlClient(url=self.gql_url, http_client=self.client.http_client)
        result = await query.runtime_public_urls(headers={"Authorization": f"Bearer {token}"})
        return result.runtime_public_urls

    async def get_current_deployment_version(self) -> Optional[str]:
        """
        Fetch the current deployment version ID from control plane.

        Returns:
            Optional[str]: VERSION_ID if found, None otherwise
        """
        from .generated.graphql_client.custom_queries import Query

        version_id_field = Query.version_id_by_client_id(self.client_id)
        result = await self._execute_query(
            version_id_field, operation_name="GetVersionIdByClientId"
        )
        return result.get("versionIdByClientId")


def _with_callback_attribution(
    service_parameters: A2AServiceParametersGQLInput | None,
) -> A2AServiceParametersGQLInput | None:
    """Merge exclusive callback inputs before GraphQL duplicate normalization."""
    current = service_parameters or A2AServiceParametersGQLInput()
    headers = callback_headers((item.key, item.value) for item in current.additional or ())
    if not headers and service_parameters is None:
        return None
    extensions = list(current.extensions or ())
    if AION_USAGE_ATTRIBUTION_HEADER in headers and USAGE_ATTRIBUTION_EXTENSION_URI_V1 not in extensions:
        extensions.append(USAGE_ATTRIBUTION_EXTENSION_URI_V1)
    return A2AServiceParametersGQLInput(
        version=current.version,
        extensions=extensions,
        additional=[A2AServiceParameterGQLInput(key=key, value=value) for key, value in headers.items()],
    )


def _to_principal_selector_gql_value(
    principal: PrincipalSelector | str | None,
) -> str | None:
    """Return the generated GraphQL value for a principal selector."""
    if principal is None:
        return None
    if isinstance(principal, PrincipalSelector):
        return principal.to_gql_value()
    if isinstance(principal, str):
        return PrincipalSelector.from_resource_uri(principal).to_gql_value()
    raise TypeError(f"unsupported principal selector type: {type(principal)!r}")


def _to_model_principal_selector_gql_value(
    principal: PrincipalSelector | str | None,
) -> str | None:
    """Return a model-service-safe GraphQL principal selector."""
    value = _to_principal_selector_gql_value(principal)
    if value is None:
        return None
    return aion_model_principal_selector_value(value)


def _to_capability_subject_gql_input(
    subject: CapabilitySubject | CapabilitySubjectGQLInput,
) -> CapabilitySubjectGQLInput:
    """Return the generated GraphQL input for a capability subject."""
    if isinstance(subject, CapabilitySubjectGQLInput):
        return subject
    if isinstance(subject, CapabilitySubject):
        return subject.to_gql_input()
    raise TypeError(f"unsupported capability subject type: {type(subject)!r}")
