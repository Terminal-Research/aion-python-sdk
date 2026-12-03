"""Per-operation attribution for the generated catalog client."""

from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx

from aion.api.callback_attribution import callback_headers
from aion.core.constants import AION_USAGE_ATTRIBUTION_HEADER
from aion.core.exceptions import AionAuthenticationError

from .generated.graphql_client.async_base_client_open_telemetry import (
    AsyncBaseClientOpenTelemetry, Response,
)
from .generated.graphql_client.base_model import UNSET
from .generated.graphql_client.operations import (
    FILE_UPLOAD_OPTIONS_GQL, INSTALLABLE_SKILL_GQL, INSTALLABLE_SKILL_MATCHES_GQL,
    INSTALLABLE_SKILL_RELEASE_GQL, REPORT_SKILL_INSTALLATION_GQL,
)

_CATALOG = frozenset((
    FILE_UPLOAD_OPTIONS_GQL, INSTALLABLE_SKILL_GQL, INSTALLABLE_SKILL_MATCHES_GQL,
    INSTALLABLE_SKILL_RELEASE_GQL, REPORT_SKILL_INSTALLATION_GQL,
))


class AionGraphQLTransport(AsyncBaseClientOpenTelemetry):
    """Forward the active invocation only on an agent's authenticated API client."""

    _forward_request_attribution = False

    def _catalog_variables(
        self, query: str, variables: dict[str, Any] | None,
        http_headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any] | None:
        if query not in _CATALOG or not self._forward_request_attribution:
            return variables

        supplied = (variables or {}).get("usageAttribution", UNSET)
        explicit = None if supplied is UNSET else supplied
        if http_headers is not None:
            headers = httpx.Headers(getattr(self.http_client, "headers", None))
            headers.update(http_headers)
            if AION_USAGE_ATTRIBUTION_HEADER in headers:
                if explicit is not None:
                    raise AionAuthenticationError(
                        "Supply usageAttribution or the Aion-Usage-Attribution header."
                    )
                # Preserve the HTTP header form after checking it against this turn.
                callback_headers(headers.multi_items())
                return variables

        carrier = callback_headers(usage_attribution=explicit).get(AION_USAGE_ATTRIBUTION_HEADER)
        if carrier is None:
            return variables
        return {**(variables or {}), "usageAttribution": carrier}

    @staticmethod
    def _sensitive(query: str, variables: dict[str, Any] | None) -> bool:
        if query in _CATALOG:
            return (variables or {}).get("usageAttribution", UNSET) not in (None, UNSET)
        # Custom documents can rename the variable or use an inline argument.
        return "usageAttribution" in query

    async def execute(
        self, query: str, operation_name: str | None = None,
        variables: dict[str, Any] | None = None, **kwargs: Any,
    ) -> Response:
        """Send an HTTP operation with attribution from this invocation."""
        variables = self._catalog_variables(query, variables, kwargs.get("headers") or {})
        if self.tracer and self._sensitive(query, variables):
            # Ariadne's payload spans include variables and inline arguments.
            with self.tracer.start_as_current_span(
                self.root_span_name, context=self.root_context, attributes={"operationName": operation_name or ""},
            ):
                return await self._execute(query, operation_name, variables, **kwargs)
        return await super().execute(query, operation_name, variables, **kwargs)

    async def execute_ws(
        self, query: str, operation_name: str | None = None,
        variables: dict[str, Any] | None = None, **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        """Send attribution in the operation payload on a WebSocket."""
        headers = {**self.ws_headers, **dict(kwargs.get("additional_headers") or {})}
        if _connection_attribution(headers) or _connection_attribution(self.ws_connection_init_payload):
            raise AionAuthenticationError("Supply usageAttribution on the GraphQL operation.")
        variables = self._catalog_variables(query, variables)
        if self.tracer and self._sensitive(query, variables):
            with self.tracer.start_as_current_span(
                self.ws_root_span_name, context=self.ws_root_context, attributes={"operationName": operation_name or ""},
            ):
                async for data in self._execute_ws(query, operation_name, variables, **kwargs):
                    yield data
        else:
            async for data in super().execute_ws(query, operation_name, variables, **kwargs):
                yield data


def _connection_attribution(parameters: Mapping[str, Any] | None) -> bool:
    for key, value in (parameters or {}).items():
        if key.casefold() in ("usageattribution", AION_USAGE_ATTRIBUTION_HEADER.casefold()):
            return True
        if key.casefold() == "headers" and isinstance(value, Mapping) and _connection_attribution(value):
            return True
    return False
