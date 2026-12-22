"""Reject callback ambiguity before it can change the selected authority."""

import pytest

from aion.api.callback_attribution import callback_headers
from aion.core.exceptions import AionAuthenticationError
from aion.core.runtime.context import AionRuntimeContext, ForwardedAttribution


@pytest.mark.parametrize("pairs", [
    [("Aion-Usage-Attribution", "one"), ("aion-usage-attribution", "one")],
    [("Aion-Usage-Attribution", "")],
    [("Aion-Principal-Selector", "")],
])
def test_ambiguous_or_obsolete_inputs_never_downgrade(pairs):
    with pytest.raises(AionAuthenticationError):
        callback_headers(pairs)


def test_explicit_carrier_cannot_replace_current_invocation():
    context = AionRuntimeContext(callback_attribution=ForwardedAttribution("current"))
    with pytest.raises(AionAuthenticationError, match="current request"):
        callback_headers(usage_attribution="other", context=context)


def test_identical_explicit_carrier_remains_opaque():
    context = AionRuntimeContext(callback_attribution=ForwardedAttribution("opaque"))
    assert callback_headers(usage_attribution="opaque", context=context) == {
        "Aion-Usage-Attribution": "opaque",
    }


def test_self_initiated_work_preserves_bearer_without_inventing_a_caller(monkeypatch):
    monkeypatch.setattr("aion.api.callback_attribution.get_aion_runtime_context", lambda: None)
    headers = {"Authorization": "Bearer version", "X-Request-ID": "request-1"}
    assert callback_headers(headers) == headers


@pytest.mark.parametrize("builder", ["mcp", "file", "model", "a2a"])
def test_active_carrierless_request_uses_deployment_attribution(monkeypatch, builder):
    from aion.api.file_service_client import aion_file_authorization_headers
    from aion.api.gql.client import _with_callback_attribution
    from aion.api.model_service_client import aion_model_request_headers
    from aion.mcp import aion_mcp_authorization_headers

    monkeypatch.setattr("aion.api.callback_attribution.get_aion_runtime_context",
                        lambda: AionRuntimeContext())
    calls = {
        "mcp": lambda: aion_mcp_authorization_headers("version"),
        "file": lambda: aion_file_authorization_headers("version"),
        "model": aion_model_request_headers,
        "a2a": lambda: _with_callback_attribution(None),
    }
    result = calls[builder]()
    if builder == "a2a":
        assert result is None
    else:
        assert "Aion-Usage-Attribution" not in result
        assert "Aion-Caller-Id" not in result


@pytest.mark.parametrize("carrier", [None, "opaque"])
@pytest.mark.parametrize("value", ["", "invented", "aion://user/untrusted"])
def test_legacy_callers_are_discarded_without_changing_attribution(carrier, value):
    context = AionRuntimeContext(
        callback_attribution=ForwardedAttribution(carrier) if carrier else None)
    headers = callback_headers([
        ("Aion-Caller-Id", value), (" aion-caller-id ", value),
        ("Authorization", "Bearer version"),
    ], context=context)
    expected = {"Authorization": "Bearer version"}
    if carrier:
        expected["Aion-Usage-Attribution"] = carrier
    assert headers == expected


@pytest.mark.parametrize("carriers", [
    [("Aion-Usage-Attribution", "")],
    [("Aion-Usage-Attribution", "one"), ("aion-usage-attribution", "two")],
])
def test_ignored_caller_cannot_hide_invalid_carriers(carriers):
    with pytest.raises(AionAuthenticationError):
        callback_headers([("Aion-Caller-Id", "ignored"), *carriers])


@pytest.mark.parametrize("client", ["mcp", "model"])
def test_managed_stage_returns_only_opaque_attribution_and_parent(monkeypatch, client):
    """Two behaviors on one trace must not share callback state or export baggage."""
    from aion.api.model_service_client import aion_model_request_headers
    from aion.core.a2a.extensions.traceability import TraceabilityExtensionV1
    from aion.core.constants import TRACEABILITY_EXTENSION_URI_V1
    from aion.core.runtime.context import AionRuntimeExtensions
    from aion.mcp import aion_mcp_authorization_headers

    parent = "00-11111111111111111111111111111111-2222222222222222-01"
    for stage in ("middleware", "terminal", "resumed"):
        context = AionRuntimeContext(
            extensions=AionRuntimeExtensions({
                TRACEABILITY_EXTENSION_URI_V1: TraceabilityExtensionV1(
                    traceparent=parent,
                    baggage={"aion.behavior.id": stage, "private": "local-only"},
                ),
            }),
            callback_attribution=ForwardedAttribution(f"opaque-{stage}"),
        )
        monkeypatch.setattr("aion.api.callback_attribution.get_aion_runtime_context", lambda: context)
        headers = (aion_model_request_headers() if client == "model"
                   else aion_mcp_authorization_headers("version"))
        assert headers["Aion-Usage-Attribution"] == f"opaque-{stage}"
        assert headers["traceparent"] == parent
        assert not {"baggage", "aion.behavior.id"} & {name.lower() for name in headers}
        assert "local-only" not in headers.values()
